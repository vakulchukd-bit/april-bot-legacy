"""APRIL Premium canonical Exkrutor processor.

Processor responsibilities:
1. accept one normalized request from bot.ru;
2. bind authenticated user/turn identity;
3. synchronize the 24h dialogue state from PostgreSQL through state_manager;
4. run the state-manager search/rerank engine;
5. build the single Interpretation structure;
6. ask C_ARTIFACT_CONTRACT for the rooms/renderers required by that interpretation;
7. make one structured Provider/Luna call;
8. optionally hand an image generation spec to the existing C_APRIL_IMAGES_GENERATOR;
9. build one SceneContract and verify identity before Web delivery;
10. persist the final USER↔APRIL pair.

No alternate route, room register or second memory store is created here.
"""
from __future__ import annotations

from typing import Any
from copy import deepcopy
import asyncio
import ast
import base64
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
import uuid
from html.parser import HTMLParser

from blocks.Premium_C_ARTIFACT_CONTRACT import (
    MachineRequest,
    MachineResponse,
    MachineScene,
    build_scene_contract,
    prepare_render_blocks_for_room_dispatch,
    get_web_renderer_registration,
    list_registered_rooms,
)
from blocks.dialog_identity import resolve_dialog_identity, assert_identity_match
from blocks.C_COPY_ROOM import attach_copy_block
from blocks.C_FILE_DELIVERY_ROOM import (
    attach_file_delivery_blocks,
    build_memory_artifact_sources,
    table_payload_to_xlsx_bytes,
    csv_text_to_xlsx_bytes,
    _safe_xlsx_filename,
    XLSX_MIME,
)
from blocks.Premium_interpretation_identity import (
    build_interpretation_identity,
    build_interpretation,
    build_question_sequence,
    interpret_request_semantics,
    analyze_dialogue_transition,
    _has_explicit_topic_introduction,
    _bare_image_object_request,
    _detect_image_modification,
    _detect_contextual_image_edit,
    refresh_scene_intent_contract as _refresh_scene_intent_contract,
)
from blocks.Premium_provider_router import generate_text
from blocks.text_module import package_provider_response
from blocks.premium_asset_store import save_asset as _save_premium_asset, load_message_assets as _load_premium_assets, decode_data_uri as _decode_asset_data_uri
from blocks.C_VIDEO import (
    classify_video_request as _classify_video_request,
    apply_video_intent_contract as _apply_video_intent_contract,
    extract_video_frames as _extract_video_frames,
    execute_video_operation as _execute_c_video_operation,
    build_video_render_block as _build_c_video_render_block,
    magic_hour_video_ready as _magic_hour_video_ready,
)
from blocks.Premium_state_manager import (
    init_db,
    is_authenticated_user,
    save_dialogue_pair,
    prepare_dialogue_context,
    build_active_work_branch_record,
    _explicit_artifact_followup_kind,
    _subject_tokens,
    _subject_overlap,
    _subject_conflicts,
)


PROCESSOR_VERSION = "april_premium_executor_single_route_v24_web_scene_delivery_integrity"
CANONICAL_ROUTE = "/api/v1/chat"


_PERIODIC_GROUPS = {
    # Main-body group placements for the conventional 18-column periodic layout.
    1: 1, 2: 18, 3: 1, 4: 2, 5: 13, 6: 14, 7: 15, 8: 16, 9: 17, 10: 18,
    11: 1, 12: 2, 13: 13, 14: 14, 15: 15, 16: 16, 17: 17, 18: 18,
}
for _z in range(19, 37):
    _PERIODIC_GROUPS[_z] = _z - 18
for _z in range(37, 55):
    _PERIODIC_GROUPS[_z] = _z - 36
_PERIODIC_GROUPS.update({55: 1, 56: 2, 87: 1, 88: 2})
for _z in range(72, 87):
    _PERIODIC_GROUPS[_z] = _z - 68
for _z in range(104, 119):
    _PERIODIC_GROUPS[_z] = _z - 100


def _reconcile_with_state_manager_semantics(
    base: dict[str, Any],
    effective: Any,
    *,
    relation: str,
    selected_pairs: Any = None,
    state_manager_context: Any = None,
) -> dict[str, Any]:
    """Adopt the State Manager's complete, evidence-backed discourse decision.

    The State Manager returns both an effective interpretation and branch evidence
    at the outer context level. These can legitimately differ: the nested semantic
    object may still say NEW_INFORMATION while the authenticated search result has
    confirmed CONTINUE + previous_answer_reference. Both parts belong to the same
    search result and must be reconciled before Interpretation/Provider.
    Explicit user topic switches and history-inventory requests remain protected.
    """
    result = dict(base or {})
    if not isinstance(effective, dict) or not effective:
        return result
    context = state_manager_context if isinstance(state_manager_context, dict) else {}
    route = _text(relation).upper()
    if route != "CONTINUE" or not (selected_pairs or []):
        return result
    if bool(
        result.get("explicit_topic_switch") or result.get("explicit_topic_introduction")
        or effective.get("explicit_topic_switch") or effective.get("explicit_topic_introduction")
        or context.get("explicit_topic_switch")
        or result.get("history_request") or effective.get("history_request") or context.get("history_request")
    ):
        return result

    effective_intent = _text(effective.get("primary_intent")).upper()
    context_latest = context.get("latest_exchange_analysis") if isinstance(context.get("latest_exchange_analysis"), dict) else {}
    effective_latest = effective.get("latest_exchange_analysis") if isinstance(effective.get("latest_exchange_analysis"), dict) else {}
    # CONTINUE alone is not enough. Require branch evidence from either the nested
    # semantic object or the outer State Manager result (which contains flags that
    # older versions did not copy into effective_interpretation).
    strong_branch_evidence = bool(
        effective.get("previous_answer_reference") or effective.get("active_branch_repair")
        or context.get("previous_answer_reference") or context.get("active_branch_repair")
        or context.get("hot_work_followup") or context.get("implicit_latest_branch_resume")
        or context.get("contextual_history_match")
        or effective_latest.get("linked") or context_latest.get("linked")
        or _text(context.get("reason")).lower() in {
            "explicit_history_resume", "hot_work_branch_first", "active_branch_repair_evidence",
            "semantic_active_branch_intent", "underspecified_turn_context",
        }
    )
    if effective_intent not in {
        "TOPIC_CONTINUATION", "PREVIOUS_ANSWER_FOLLOWUP", "ACTIVE_BRANCH_REPAIR",
    } and not strong_branch_evidence:
        return result

    # Fold outer search evidence into one semantic object before copying fields.
    effective = dict(effective)
    for key in (
        "previous_answer_reference", "active_branch_repair", "factual_verification_request",
        "latest_exchange_analysis", "reason", "user_operation", "source_retrieval",
        "active_work_branch", "hot_work_followup", "implicit_latest_branch_resume",
        "contextual_history_match",
    ):
        if key not in effective or effective.get(key) in (None, "", False, {}, []):
            if key in context and context.get(key) not in (None, "", False, {}, []):
                effective[key] = deepcopy(context[key])
    if context.get("previous_answer_reference"):
        effective["previous_answer_reference"] = True
    if context.get("active_branch_repair"):
        effective["active_branch_repair"] = True
    if not effective_latest and context_latest:
        effective["latest_exchange_analysis"] = deepcopy(context_latest)

    semantic_keys = (
        "primary_intent", "direction", "time_scope", "topic_reference",
        "requires_memory", "history_request", "history_recall", "search_scope",
        "relation_hint", "previous_answer_reference", "active_branch_repair",
        "factual_verification_request", "dialogue_profile_request",
        "dialogue_history_intent_kind", "dialogue_retrieval_plan", "reason",
        "speech_act", "communicative_act", "pragmatic_intent", "message_function",
        "recommended_response_action", "tone", "context_dependent_question",
        "context_dependent_reaction", "latest_exchange_analysis", "recent_branch_anchor",
    )
    for key in semantic_keys:
        if key in effective:
            result[key] = deepcopy(effective[key])

    for nested_key in ("features", "pragmatic_features", "dialogue_act_profile"):
        before = result.get(nested_key) if isinstance(result.get(nested_key), dict) else {}
        after = effective.get(nested_key) if isinstance(effective.get(nested_key), dict) else {}
        if before or after:
            merged = dict(before)
            merged.update(deepcopy(after))
            result[nested_key] = merged

    result["primary_intent"] = "TOPIC_CONTINUATION"
    result["requires_memory"] = True
    result["history_request"] = False
    result["relation_hint"] = "CONTINUE"
    result["previous_answer_reference"] = bool(result.get("previous_answer_reference") or context.get("previous_answer_reference") or strong_branch_evidence)
    result["active_branch_repair"] = bool(result.get("active_branch_repair") or context.get("active_branch_repair"))
    merged_features = result.get("features") if isinstance(result.get("features"), dict) else {}
    if result["previous_answer_reference"]:
        merged_features["previous_answer_reference"] = True
        merged_features["context_dependent_question"] = True
    if result["active_branch_repair"]:
        merged_features["active_branch_repair"] = True
    result["features"] = merged_features
    result["state_manager_semantics_adopted"] = True
    result["state_manager_relation"] = route
    result["state_manager_reason"] = _text(context.get("reason") or result.get("reason") or "verified_recent_exchange_semantics")[:100]
    result["state_manager_relation_confidence"] = context.get("relation_confidence")
    result["state_manager_matched_message_id"] = _text(
        (result.get("latest_exchange_analysis") or {}).get("matched_recent_exchange_id")
        if isinstance(result.get("latest_exchange_analysis"), dict) else ""
    )[:120]
    return result


def _resolve_premium_it_room_screenshot_variant(resolved_asset: Any) -> dict[str, Any]:
    """Resolve one manifest screenshot when an exporter added a numeric suffix.

    The lookup is confined to the IT ROOM screenshot directory, matches the
    exact manifest basename plus an optional ``(N)`` suffix, and requires the
    exact documented PNG dimensions. Ambiguous or mismatched files are rejected.
    """
    result = dict(resolved_asset) if isinstance(resolved_asset, dict) else {}
    if result.get("exists") or not result.get("expected_relative_path"):
        return result
    try:
        screenshot_root = (Path(__file__).resolve().parents[1] / "blocks" / "assets" / "it_room" / "screenshots").resolve()
        expected_name = Path(_text(result.get("expected_relative_path"))).name
        expected_stem = Path(expected_name).stem
        expected_suffix = Path(expected_name).suffix or ".png"
        name_pattern = re.compile(
            rf"^{re.escape(expected_stem)}(?:\s*\(\d+\))?{re.escape(expected_suffix)}$",
            re.IGNORECASE,
        )
        matches: list[Path] = []
        for candidate in screenshot_root.iterdir():
            if not candidate.is_file() or not name_pattern.match(candidate.name):
                continue
            candidate_path = candidate.resolve()
            candidate_path.relative_to(screenshot_root)
            png_head = candidate_path.read_bytes()[:24]
            if len(png_head) < 24 or not png_head.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            actual_size = [int.from_bytes(png_head[16:20], "big"), int.from_bytes(png_head[20:24], "big")]
            expected_size = list(result.get("resolution") or [])
            if len(expected_size) == 2 and actual_size != [int(expected_size[0]), int(expected_size[1])]:
                continue
            matches.append(candidate_path)
        if len(matches) == 1:
            result.update({
                "exists": True,
                "path": str(matches[0]),
                "mime_type": "image/png",
                "resolution": list(result.get("resolution") or []),
                "filename_variant": matches[0].name,
                "resolution_method": "canonical_manifest_name_with_unique_numbered_suffix",
            })
        elif len(matches) > 1:
            result["reason"] = "ambiguous_numbered_screenshot_files"
    except Exception as error:
        result["resolution_error"] = type(error).__name__
    return result



def _attach_premium_private_ui_reference_images(
    screen_rows: Any,
    visual_context: list[dict[str, Any]],
    *,
    max_images: int = 1,
) -> int:
    """Attach selected IT Room captures to the Provider as private vision references.

    These PNGs are only used to read the actual page composition, labels and
    visual hierarchy. They are never user uploads, edit sources, output assets,
    Gallery blocks or persisted conversation attachments.
    """
    if not isinstance(screen_rows, list) or not isinstance(visual_context, list):
        return 0
    try:
        image_limit = max(0, min(int(max_images or 0), 2))
    except (TypeError, ValueError):
        image_limit = 0
    if image_limit <= 0:
        return 0
    try:
        from blocks.C_IT_ROOM import resolve_april_ui_screenshot
    except Exception:
        return 0

    screenshot_root = None
    try:
        screenshot_root = (
            Path(__file__).resolve().parents[1]
            / "blocks" / "assets" / "it_room" / "screenshots"
        ).resolve()
    except Exception:
        screenshot_root = None

    existing_ids = {
        _text(item.get("private_reference_asset_id"))
        for item in visual_context if isinstance(item, dict)
    }
    added = 0
    seen_ids: set[str] = set()
    for row in screen_rows:
        if added >= image_limit:
            break
        if not isinstance(row, dict):
            continue
        asset_id = _text(row.get("screenshot_asset_ref"))
        if not asset_id or asset_id in seen_ids or asset_id in existing_ids:
            continue
        seen_ids.add(asset_id)

        try:
            resolved = resolve_april_ui_screenshot(asset_id)
            if not isinstance(resolved, dict):
                continue
            if not resolved.get("exists"):
                resolved = _resolve_premium_it_room_screenshot_variant(resolved)
            if not resolved.get("exists"):
                continue
            image_path = Path(_text(resolved.get("path"))).resolve()
            if screenshot_root is None:
                continue
            # Strictly confine reads to the sanitized IT Room asset directory.
            image_path.relative_to(screenshot_root)
            if not image_path.is_file():
                continue
            size_bytes = image_path.stat().st_size
            if size_bytes <= 0 or size_bytes > 1_500_000:
                continue
            raw = image_path.read_bytes()
            if len(raw) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            width = int.from_bytes(raw[16:20], "big")
            height = int.from_bytes(raw[20:24], "big")
            expected_resolution = row.get("viewport")
            if isinstance(expected_resolution, dict):
                expected_width = int(expected_resolution.get("width") or 0)
                expected_height = int(expected_resolution.get("height") or 0)
                if expected_width and expected_height and (width, height) != (expected_width, expected_height):
                    continue
            visual_context.append({
                "type": "input_image",
                "image_url": _mime_data_uri(raw, "image/png"),
                "filename": f"private-april-ui-reference-{added + 1}.png",
                "source_type": "private_april_ui_reference",
                "mime_type": "image/png",
                "sequence_index": -1000 + added,
                "recalled_from_memory": False,
                "asset_role": "internal_reference",
                "internal_reference_only": True,
                "never_use_as_edit_source": True,
                "never_attach_to_answer": True,
                "private_reference_asset_id": asset_id,
                "analysis_summary": (
                    "PRIVATE IT ROOM VISUAL REFERENCE — use only to read April's actual screen layout, "
                    "card order, visible labels, color palette and relative control positions. "
                    "This is not a user upload, not the current user's live account screen, not an edit source, "
                    "and must never be displayed or attached to the answer. Do not copy personal or dynamic values."
                ),
                "width": width,
                "height": height,
            })
            added += 1
        except (OSError, ValueError, TypeError, OverflowError):
            continue
        except Exception:
            # Missing/invalid reference images must not fail an otherwise valid text answer.
            continue
    return added


def _premium_active_branch_has_ui_screenshot_context(dialogue_context: Any) -> bool:
    """True only for the exact currently linked April UI exchange."""
    if not isinstance(dialogue_context, dict):
        return False
    if (
        dialogue_context.get("explicit_topic_switch")
        or dialogue_context.get("explicit_topic_introduction")
        or dialogue_context.get("semantic_subject_switch")
        or dialogue_context.get("unrelated_active_work_topic")
        or dialogue_context.get("new_work_root_request")
    ):
        return False
    try:
        from blocks.C_IT_ROOM import resolve_active_site_ui_pair
        return bool(resolve_active_site_ui_pair(dialogue_context))
    except Exception:
        return False


def _premium_is_existing_ui_screenshot_followup(text: Any, dialogue_context: Any) -> bool:
    """Detect an explicit screenshot-show action whose subject is the active UI branch."""
    low = _text(text).lower().replace("ё", "е")
    screenshot_reference = bool(re.search(
        r"(?:скриншот\w*|скрин\w*|снимок\s+экрана|screenshot\w*|screen\s*capture)",
        low, re.I,
    ))
    show_action = bool(re.search(
        r"(?:покаж\w*|показ\w*|укаж\w*|отмет\w*|обвед\w*|подсвет\w*|"
        r"пришл\w*|отправ\w*|скин\w*|дай\w*|предостав\w*|send|share|attach|give|show|point\s+out|mark|highlight)",
        low, re.I,
    ))
    if not (screenshot_reference and show_action):
        return False
    # An explicit new-topic marker wins over a contextual screenshot reference.
    if re.search(r"(?:другая\s+тема|перейдем\s+к|теперь\s+о|отдельный\s+вопрос|сменим\s+тему|new\s+topic|different\s+question)", low, re.I):
        return False
    return _premium_active_branch_has_ui_screenshot_context(dialogue_context)


def _premium_is_ui_location_visual_request(text: Any) -> bool:
    """A direct 'show me where' April-UI request can use an existing screen capture."""
    low = _text(text).lower().replace("ё", "е")
    return bool(re.search(
        r"(?:покаж\w*|укаж\w*|show|point\s+out).{0,70}(?:где|куда|в\s+каком\s+месте|расположен\w*|where|which\s+place)",
        low, re.I | re.S,
    ))


def _premium_interpreted_ui_visual_mode(
    interpretation: Any, question_sequence: Any = None
) -> str:
    """Return a UI renderer only when Interpretation already authorized one.

    The user's word "screenshot" identifies the subject/reference, not the output
    renderer. The private IT Room map supplies UI facts; the interpreted action
    contract decides whether the response is text, a diagram, or an image.
    """
    if not isinstance(interpretation, dict):
        return ""
    intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    visual = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
    structure = interpretation.get("request_structure") if isinstance(interpretation.get("request_structure"), dict) else {}

    explicit_mode = _text(
        intent.get("ui_visualization_mode") or visual.get("ui_visualization_mode")
        or structure.get("ui_visualization_mode")
    ).strip().lower()
    if explicit_mode in {"diagram", "image"}:
        return explicit_mode

    outputs: list[str] = []
    for source in (
        intent.get("requested_outputs"),
        interpretation.get("requested_outputs"),
        structure.get("output_plan"),
    ):
        if isinstance(source, (list, tuple, set)):
            outputs.extend(_text(value).lower() for value in source)
    for item in question_sequence if isinstance(question_sequence, list) else []:
        if not isinstance(item, dict):
            continue
        child = item.get("output_types")
        if isinstance(child, (list, tuple, set)):
            outputs.extend(_text(value).lower() for value in child)
        contract = item.get("action_contract")
        if isinstance(contract, dict):
            contract_outputs = contract.get("output_types")
            if isinstance(contract_outputs, (list, tuple, set)):
                outputs.extend(_text(value).lower() for value in contract_outputs)

    normalized = {value for value in outputs if value}
    wants_diagram = bool(intent.get("wants_diagram")) or bool(visual.get("wants_diagram"))
    wants_image = bool(intent.get("wants_image")) or bool(visual.get("wants_image"))
    diagram_selected = wants_diagram or bool(normalized.intersection({"diagram", "svg", "flowchart", "schematic"}))
    image_selected = wants_image or bool(normalized.intersection({"image", "gallery", "generated_image", "image_gallery"}))

    # If the interpreter selected both, retain its multi-output plan as-is rather
    # than arbitrarily collapsing it to a single renderer here.
    if diagram_selected and image_selected:
        return ""
    if diagram_selected:
        return "diagram"
    if image_selected:
        return "image"
    return ""


def _authorize_premium_ui_visualization(
    interpretation: dict[str, Any], question_sequence: list[dict[str, Any]], *, mode: str, reason: str = ""
) -> str:
    """Synchronize a confirmed UI visual request with the one SceneContract.

    IT ROOM screenshot files remain private visual references. The selected renderer
    creates an illustrative UI reconstruction; this helper never attaches a source
    PNG and never claims that a generated visual is a live screenshot.
    """
    chosen = "diagram" if _text(mode).lower() == "diagram" else "image"
    intent = interpretation.setdefault("intent", {})
    if not isinstance(intent, dict):
        intent = {}
        interpretation["intent"] = intent
    outputs = intent.get("requested_outputs")
    outputs = list(outputs) if isinstance(outputs, (list, tuple, set)) else ["text"]
    outputs = [
        _text(value).lower() for value in outputs
        if _text(value).lower() not in {"image", "diagram", "gallery", "generated_image", "image_gallery"}
    ]
    if "text" not in outputs:
        outputs.insert(0, "text")
    outputs.append(chosen)
    intent["requested_outputs"] = list(dict.fromkeys(outputs))
    intent["ui_visual_reconstruction_request"] = True
    intent["ui_visualization_mode"] = chosen
    intent["site_screenshot_request"] = False
    intent["site_screenshot_source"] = ""
    intent["image_edit_requested"] = False
    intent["reuse_saved_image"] = False
    if chosen == "image":
        intent["wants_image"] = True
        intent["image_operation"] = "generate"
        intent["image_generation_blocked"] = False
        intent["image_output_permission"] = True
        intent["explicit_generation_request"] = True
        intent["wants_diagram"] = False
        if _text(intent.get("task")).lower() in {"answer_request", ""}:
            intent["task"] = "generate_image"
    else:
        intent["wants_image"] = False
        intent["image_operation"] = "none"
        intent["image_generation_blocked"] = True
        intent["image_output_permission"] = False
        intent["explicit_generation_request"] = False
        intent["wants_diagram"] = True
        intent["site_navigation_diagram_required"] = True
    visual = interpretation.get("visual")
    if not isinstance(visual, dict):
        visual = {}
        interpretation["visual"] = visual
    visual.update({
        "ui_visualization_request": True,
        "ui_visualization_mode": chosen,
        "ui_visual_reference_role": "internal_it_room_layout_map_only",
        "ui_visual_must_be_labelled_illustrative": True,
        "ui_visual_never_attach_source_screenshot": True,
        "ui_visual_reason": _text(reason)[:120],
    })
    for item in question_sequence:
        if not isinstance(item, dict):
            continue
        child = item.get("output_types")
        child = list(child) if isinstance(child, (list, tuple, set)) else ["text"]
        child = [
            _text(value).lower() for value in child
            if _text(value).lower() not in {"image", "diagram", "gallery", "generated_image", "image_gallery"}
        ]
        if "text" not in child:
            child.insert(0, "text")
        child.append(chosen)
        item["output_types"] = list(dict.fromkeys(child))
        contract = item.get("action_contract")
        if isinstance(contract, dict):
            contract["output_types"] = list(item["output_types"])
            contract["action"] = "GENERATE_NEW_IMAGE" if chosen == "image" else "RENDER_DIAGRAM"
            contract["domain"] = "april_ui"
            contract["target"] = "source_grounded_ui_reconstruction"
    structure = interpretation.get("request_structure")
    if isinstance(structure, dict):
        structure["ui_visual_reconstruction_request"] = True
        structure["ui_visualization_mode"] = chosen
        structure["site_screenshot_request"] = False
        structure["question_sequence"] = question_sequence
        structure["output_plan"] = list(intent["requested_outputs"])
        presentation = structure.get("presentation_sequence")
        if isinstance(presentation, list):
            for item in presentation[-1:]:
                if not isinstance(item, dict):
                    continue
                child = item.get("output_types")
                child = list(child) if isinstance(child, (list, tuple, set)) else ["text"]
                child = [
                    _text(value).lower() for value in child
                    if _text(value).lower() not in {"image", "diagram", "gallery", "generated_image", "image_gallery"}
                ]
                child.append(chosen)
                item["output_types"] = list(dict.fromkeys(child))
    interpretation["requested_outputs"] = list(intent["requested_outputs"])
    return chosen


def _apply_reconciled_semantics_to_sequence_item(item: dict[str, Any], semantics: dict[str, Any], relation: str) -> None:
    """Keep ordered task metadata in agreement without changing render outputs."""
    if not isinstance(item, dict) or not isinstance(semantics, dict):
        return
    outputs = list(item.get("output_types") or ["text"])
    item["semantic_intent"] = _text(semantics.get("primary_intent") or item.get("semantic_intent"))
    item["search_direction"] = _text(semantics.get("direction") or item.get("search_direction"))
    item["topic_reference"] = _text(semantics.get("topic_reference") or item.get("topic_reference"))
    item["time_scope"] = _text(semantics.get("time_scope") or item.get("time_scope"))
    item["requires_memory"] = bool(semantics.get("requires_memory"))
    item["previous_answer_reference"] = bool(semantics.get("previous_answer_reference"))
    item["active_branch_repair"] = bool(semantics.get("active_branch_repair"))
    item["relation"] = _text(relation).upper()
    item["output_types"] = outputs or ["text"]
    search = dict(item.get("dialogue_search") or {})
    search.update({
        "relation": _text(relation).upper(),
        "semantic_intent": item["semantic_intent"],
        "search_direction": item["search_direction"],
        "topic_reference": item["topic_reference"],
        "previous_answer_reference": item["previous_answer_reference"],
        "state_manager_semantics_adopted": True,
    })
    item["dialogue_search"] = search


def _period_for_atomic_number(number: int) -> int:
    if number <= 2:
        return 1
    if number <= 10:
        return 2
    if number <= 18:
        return 3
    if number <= 36:
        return 4
    if number <= 54:
        return 5
    if number <= 86:
        return 6
    return 7


def _normalize_saved_periodic_table(block: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Turn a legacy period→semicolon-list table into validated, cell-level data.

    Nothing is invented: every element number, symbol and name must be present in
    the saved TableBlock, each number 1..118 must occur exactly once, and every
    entry must belong to the period stated in its source row.
    """
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else block
    headers = payload.get("headers") or payload.get("columns")
    rows = payload.get("rows") or payload.get("data")
    # Older saved TableBlocks can carry their only source representation as
    # Markdown. Parse the real two-column cells rather than exporting the prose
    # representation as a generic text file.
    if not (isinstance(headers, list) and len(headers) == 2 and isinstance(rows, list) and rows):
        markdown_source = next((
            str(payload.get(key) or "") for key in ("markdown", "content", "text")
            if isinstance(payload.get(key), str) and payload.get(key).strip()
        ), "")
        lines = markdown_source.replace("\r", "").splitlines()
        parsed_headers: list[str] = []
        parsed_rows: list[list[str]] = []

        def _markdown_cells(line: str) -> list[str]:
            value = line.strip()
            if value.startswith("|"):
                value = value[1:]
            if value.endswith("|"):
                value = value[:-1]
            return [cell.strip().replace("\\|", "|") for cell in value.split("|")]

        for index in range(max(0, len(lines) - 1)):
            candidate_headers = _markdown_cells(lines[index]) if "|" in lines[index] else []
            separator = _markdown_cells(lines[index + 1]) if "|" in lines[index + 1] else []
            if len(candidate_headers) != 2 or len(separator) != 2:
                continue
            if not all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in separator):
                continue
            candidate_rows: list[list[str]] = []
            for line in lines[index + 2:]:
                if not line.strip():
                    if candidate_rows:
                        break
                    continue
                cells = _markdown_cells(line) if "|" in line else []
                if len(cells) != 2:
                    break
                candidate_rows.append(cells)
            if candidate_rows:
                parsed_headers, parsed_rows = candidate_headers, candidate_rows
                break
        if parsed_headers and parsed_rows:
            headers, rows = parsed_headers, parsed_rows
        else:
            return None, "not_two_column_period_list"
    header_text = " ".join(str(value or "").casefold() for value in headers)
    if not ("период" in header_text or "period" in header_text) or not (
        "элемент" in header_text or "element" in header_text
    ):
        return None, "not_period_elements_table"

    elements: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            return None, "malformed_period_row"
        try:
            period = int(str(row[0]).strip())
        except (TypeError, ValueError):
            return None, "invalid_period_number"
        if period < 1 or period > 7:
            return None, "period_out_of_range"
        raw_cell = str(row[1] or "")
        entries = [part.strip().strip("•*- ") for part in re.split(r"[;；\n]+", raw_cell) if part.strip()]
        if not entries:
            return None, "empty_element_list"
        for entry in entries:
            match = re.match(
                r"^(\d{1,3})\s+([A-Z][a-z]?)\s*(?:[—–−-]\s*)?(.+?)\s*$",
                entry,
            )
            if not match:
                return None, "unparsed_element_entry"
            number = int(match.group(1))
            symbol = match.group(2)
            name = match.group(3).strip(" —–−-")
            if number < 1 or number > 118 or not name:
                return None, "invalid_element_fields"
            if _period_for_atomic_number(number) != period:
                return None, "period_number_conflict"
            if number in elements:
                return None, "duplicate_atomic_number"
            elements[number] = {"number": number, "symbol": symbol, "name": name, "period": period}

    if set(elements) != set(range(1, 119)):
        return None, f"element_coverage_{len(elements)}_of_118"
    symbols = [item["symbol"] for item in elements.values()]
    if len(set(symbols)) != 118:
        return None, "duplicate_element_symbol"

    headers_out = ["Период"] + [f"Группа {index}" for index in range(1, 19)]
    grid_rows: list[list[str]] = []
    for period in range(1, 8):
        row = [f"Период {period}"] + [""] * 18
        for number, group in _PERIODIC_GROUPS.items():
            item = elements[number]
            if item["period"] == period:
                row[group] = f'{number} {item["symbol"]} — {item["name"]}'
        grid_rows.append(row)

    all_elements_headers = ["Атомный номер", "Символ", "Название элемента", "Период", "Группа / блок"]
    all_elements_rows = []
    for number in range(1, 119):
        item = elements[number]
        if 57 <= number <= 71:
            location = "Лантаноид"
        elif 89 <= number <= 103:
            location = "Актиноид"
        else:
            location = str(_PERIODIC_GROUPS[number])
        all_elements_rows.append([number, item["symbol"], item["name"], item["period"], location])

    def _series_sheet(start: int, end: int) -> dict[str, Any]:
        return {
            "title": "Лантаноиды" if start == 57 else "Актиноиды",
            "headers": ["Атомный номер", "Символ", "Название элемента"],
            "rows": [[n, elements[n]["symbol"], elements[n]["name"]] for n in range(start, end + 1)],
        }

    series_rows = []
    for title, start, end in (("Лантаноиды", 57, 71), ("Актиноиды", 89, 103)):
        row = [title, "", ""]
        row.extend(f'{n} {elements[n]["symbol"]} — {elements[n]["name"]}' for n in range(start, end + 1))
        row.append("")
        series_rows.append(row)
    grid_rows.extend(series_rows)

    normalized = deepcopy(block)
    normalized_payload = deepcopy(payload)
    normalized_payload.update({
        "title": "Периодическая таблица химических элементов",
        "caption": "18 групп и 7 периодов; каждый элемент занимает отдельную ячейку. Полный алфавитно-числовой список и f-блоки находятся на дополнительных листах Excel.",
        "headers": headers_out,
        "columns": headers_out,
        "rows": grid_rows,
        "additional_sheets": [
            {"title": "Все элементы", "headers": all_elements_headers, "rows": all_elements_rows},
            _series_sheet(57, 71),
            _series_sheet(89, 103),
        ],
        "table_schema": "april.table.scene.v3",
        "periodic_table_recovery": {
            "source": "saved_structured_table",
            "source_element_count": 118,
            "normalized_element_count": 118,
            "layout": "18_groups_7_periods_with_f_block_sheets",
        },
    })
    if isinstance(normalized.get("payload"), dict):
        normalized["payload"] = normalized_payload
    else:
        normalized.update(normalized_payload)
    normalized["type"] = "table"
    normalized["artifact_type"] = "table"
    normalized.setdefault("renderer", get_web_renderer_registration("table").get("renderer", "TableBlock"))
    normalized.setdefault("viewer", get_web_renderer_registration("table").get("viewer", "TableBlock"))
    normalized["explanation"] = "Все 118 элементов разложены по отдельным ячейкам: основная сетка показывает группы и периоды, дополнительные листы Excel содержат полный список и оба f-блока."
    return normalized, "normalized_118_elements"


def _resolve_artifact_delivery_kind(query: str, requested_outputs: Any) -> str:
    """Resolve an explicit file-delivery request to its named saved artifact family.

    The general state-manager helper intentionally does not treat every "give me
    a table" as a historical edit. Here the provider interpretation has already
    classified the request as a file export, so the named family plus an explicit
    download/delivery phrase is enough to select the corresponding active-branch
    source. The caller still requires an authenticated selected pair before reuse.
    """
    kind = _explicit_artifact_followup_kind(query)
    if kind:
        return kind
    requested = {str(value).strip().lower() for value in (requested_outputs or []) if str(value).strip()}
    if "file" not in requested:
        return ""
    text = str(query or "").lower().replace("ё", "е")
    # An explicit creation/build instruction starts a new artifact. Do not
    # replace it with an older saved table merely because a prior branch exists.
    explicit_creation = bool(re.search(
        r"(?:\bсозда\w*|\bпостро\w*|\bсгенерир\w*|\bсостав\w*|\bнарис\w*|"
        r"\bcreate\w*|\bbuild\w*|\bgenerate\w*|\bmake\b)"
        r".{0,40}(?:\bтаблиц\w*\b|\bкод\w*\b|\bскрипт\w*\b|\bграфик\w*\b|\bдиаграмм\w*\b|"
        r"\btable\b|\bcode\b|\bscript\b|\bgraph\b|\bchart\b)",
        text, re.IGNORECASE,
    ))
    if explicit_creation:
        return ""
    delivery_requested = bool(re.search(
        r"(?:\bвыдай\w*|\bпришл\w*|\bдай\w*|\bскачай\w*|\bсохрани\w*|"
        r"\bdownload\b|\bexport\b|\bsend\b|\battach\b)"
        r"|(?:\bв\s+файл\w*\b|\bфайлом\b|\bдля\s+скачиван\w*\b|\bas\s+a\s+file\b)",
        text, re.IGNORECASE,
    ))
    if not delivery_requested:
        return ""
    family_patterns = (
        ("table", r"(?:\bтаблиц\w*\b|\btable\b)"),
        ("code", r"(?:\bкод\w*\b|\bскрипт\w*\b|\bcode\b|\bscript\b)"),
        ("graph", r"(?:\bграфик\w*\b|\bдиаграмм\w*\b|\bgraph\b|\bchart\b|\bplot\b)"),
        ("diagram", r"(?:\bсхем\w*\b|\bdiagram\b)"),
        ("formula", r"(?:\bформул\w*\b|\bуравнен\w*\b|\bformula\b|\bequation\b)"),
        ("copy", r"(?:\bкопируем\w*\s+текст\w*\b|\bcopyable\s+text\b)"),
    )
    return next((family for family, pattern in family_patterns
                 if family in requested and re.search(pattern, text, re.IGNORECASE)), "")


def _restore_saved_renderer_blocks(
    pair: dict[str, Any], requested_outputs: Any, current_request: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Restore selected, non-binary render blocks from the matched Premium DB pair."""
    requested = {str(value).strip().lower() for value in (requested_outputs or []) if str(value).strip()}
    explicit_kind = _explicit_artifact_followup_kind(current_request)
    if not explicit_kind and "file" in requested:
        explicit_kind = _resolve_artifact_delivery_kind(current_request, requested)
    source_blocks = pair.get("assistant_structured_output")
    if not isinstance(source_blocks, list):
        source_blocks = []
    # `assistant_structured_output` is the lightweight renderer index. The exact
    # value-bearing source is also stored in `protected_structured_data` so it
    # survives older rows, stripped renderer envelopes and file-only responses.
    # Rehydrate that canonical record when the renderer index is missing or has
    # no value-bearing block of a requested family.
    protected_record = pair.get("protected_structured_data")
    protected_items = protected_record.get("items") if isinstance(protected_record, dict) else []
    if isinstance(protected_items, list):
        for item in protected_items[:24]:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            data = item.get("data")
            if not isinstance(data, dict):
                continue
            normalized_kind = {"table_data": "table", "chart": "graph", "plot": "graph", "source_code": "code"}.get(kind, kind)
            if normalized_kind not in {"table", "graph", "diagram", "formula", "code", "link", "copy"}:
                continue
            # A complete renderer block is already the primary source. Add the
            # protected copy only when the lightweight block is absent or is an
            # empty shell, avoiding duplicate tables/charts in the visible scene.
            existing_value = False
            for existing in source_blocks:
                if not isinstance(existing, dict):
                    continue
                existing_kind = str(existing.get("type") or existing.get("artifact_type") or existing.get("kind") or "").strip().lower()
                existing_kind = {"table_data": "table", "chart": "graph", "plot": "graph", "source_code": "code"}.get(existing_kind, existing_kind)
                if existing_kind != normalized_kind:
                    continue
                existing_payload = existing.get("payload") if isinstance(existing.get("payload"), dict) else existing
                if normalized_kind == "table":
                    existing_value = bool(
                        (isinstance(existing_payload.get("headers") or existing_payload.get("columns"), list)
                         and (existing_payload.get("rows") or existing_payload.get("data")))
                        or any(str(existing_payload.get(key) or "").strip() for key in ("markdown", "content", "text"))
                    )
                elif normalized_kind == "code":
                    existing_value = any(str(existing_payload.get(key) or "").strip() for key in ("code", "source_code", "content", "text"))
                elif normalized_kind == "graph":
                    existing_value = any(existing_payload.get(key) not in (None, "", [], {}) for key in ("series", "points", "nodes", "data", "values", "edges"))
                else:
                    existing_value = bool(existing_payload)
                if existing_value:
                    break
            if existing_value:
                continue
            # Preserve nested renderer payload exactly; older protected records
            # may instead store the structured fields directly in `data`.
            recovered = deepcopy(data)
            recovered["type"] = normalized_kind
            recovered["artifact_type"] = normalized_kind
            registration = get_web_renderer_registration(normalized_kind)
            recovered.setdefault("renderer", registration.get("renderer") or "MessageTextBlock")
            recovered.setdefault("viewer", registration.get("viewer") or recovered["renderer"])
            source_blocks.append(recovered)

    if not source_blocks:
        return [], {"source_blocks": 0, "restored_blocks": 0, "restored_types": []}

    aliases = {
        "table_data": "table", "chart": "graph", "plot": "graph", "source_code": "code",
        "equation": "formula", "math": "formula", "latex": "formula",
        "hyperlink": "link", "links": "link", "url": "link", "svg": "diagram",
        "flowchart": "diagram", "mermaid": "diagram", "image_gallery": "gallery",
        "image_artifact": "image", "generated_image": "image",
        "copy_block": "copy", "copyable_text": "copy", "text_copy_block": "copy",
    }
    allowed = {"table", "graph", "diagram", "formula", "code", "link", "copy", "image", "gallery", "audio", "video"}
    if explicit_kind and explicit_kind not in {"file", ""}:
        wanted = {explicit_kind}
    elif "file" in requested:
        # A file request with no named family can still recover the concrete
        # saved tabular/source object, but does not attach unrelated visual media.
        wanted = {"table", "code"}
    else:
        wanted = requested.intersection(allowed)
        if not wanted:
            wanted = allowed

    restored: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for original in source_blocks:
        if not isinstance(original, dict):
            continue
        raw_kind = str(original.get("type") or original.get("artifact_type") or original.get("kind") or "").strip().lower()
        kind = aliases.get(raw_kind, raw_kind)
        if kind not in allowed or kind not in wanted:
            continue
        payload = original.get("payload") if isinstance(original.get("payload"), dict) else original
        # Do not revive image/video/audio shells after binary payloads were stripped
        # from dialogue memory. They need the authenticated durable-asset path.
        if kind in {"image", "gallery", "audio", "video"}:
            source = payload.get("asset_ref") if isinstance(payload.get("asset_ref"), dict) else {}
            safe_url = any(str(payload.get(key) or "").startswith(("https://", "http://")) for key in ("src", "url", "href"))
            if not (source.get("message_id") and source.get("sha256") and safe_url):
                continue
        if kind == "table":
            headers = payload.get("headers") or payload.get("columns")
            rows = payload.get("rows") or payload.get("data")
            markdown = any(isinstance(payload.get(key), str) and payload.get(key).strip() for key in ("markdown", "content", "text"))
            if not ((isinstance(headers, list) and headers and isinstance(rows, list) and rows) or markdown):
                continue
        elif kind == "code":
            if not any(str(payload.get(key) or "").strip() for key in ("code", "source_code", "content", "text")):
                continue
        elif kind == "graph":
            if not any(payload.get(key) not in (None, "", [], {}) for key in ("series", "points", "nodes", "data", "values", "edges")):
                continue
        elif kind == "diagram":
            if not any(payload.get(key) not in (None, "", [], {}) for key in ("svg", "mermaid", "elements", "nodes", "edges", "source")):
                continue
        elif kind == "formula":
            if not any(str(payload.get(key) or "").strip() for key in ("latex", "formula", "expression", "math", "content")):
                continue
        elif kind == "link":
            if not any(str(payload.get(key) or "").startswith(("https://", "http://")) for key in ("url", "href", "uri")) and not isinstance(payload.get("links"), list):
                continue
        elif kind == "copy":
            if not any(str(payload.get(key) or "").strip() for key in ("content", "text", "code")):
                continue
        restored_block = deepcopy(original)
        restored_block["type"] = kind
        restored_block["artifact_type"] = kind
        registration = get_web_renderer_registration(kind)
        restored_block.setdefault("renderer", registration.get("renderer") or "MessageTextBlock")
        restored_block.setdefault("viewer", registration.get("viewer") or restored_block["renderer"])
        if kind == "table" and explicit_kind == "table":
            # The active branch supplies the artifact identity; users often say
            # only "Переделай таблицу" on follow-up turns. Validate the saved
            # table's own headers and all 118 source rows instead of requiring
            # them to repeat "periodic table" in every message.
            normalized, status = _normalize_saved_periodic_table(restored_block)
            if normalized is not None:
                restored_block = normalized
                periodic_status = status
            else:
                periodic_status = status
        else:
            periodic_status = "not_applicable"
        key = (kind, str(restored_block.get("id") or payload.get("title") or payload.get("filename") or len(restored)))
        if key in seen:
            continue
        seen.add(key)
        restored.append(restored_block)
        if len(restored) >= 8:
            break

    return restored, {
        "source_blocks": len(source_blocks),
        "protected_items": len(protected_items) if isinstance(protected_items, list) else 0,
        "restored_blocks": len(restored),
        "restored_types": [str(block.get("type") or "") for block in restored],
        "periodic_table_status": locals().get("periodic_status", "not_applicable"),
        "explicit_artifact_kind": explicit_kind,
    }


def _parse_serialized_graph_answer(value: Any) -> dict[str, Any] | None:
    """Safely recognize a machine graph object accidentally placed in user-visible prose."""
    text = str(value or "").strip()
    if not text or len(text) > 30000 or not (text.startswith("{") and text.endswith("}")):
        return None
    if not re.search(
        r"(?i)(?:['\"]graph['\"]\s*:|['\"]graph_payload['\"]\s*:|"
        r"['\"]source_endpoints['\"]\s*:|['\"]assumption['\"]\s*:|"
        r"['\"]series['\"]\s*:|['\"]points['\"]\s*:)",
        text,
    ):
        return None
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return None
    if not isinstance(parsed, dict):
        return None
    graph = parsed.get("graph") or parsed.get("graph_payload")
    if isinstance(graph, dict) and any(key in graph for key in ("series", "points", "values", "x_values", "x_axis")):
        return parsed

    # Current model output can put a valid graph payload directly into `content`
    # as a Python dictionary: {title, units, series:[{label, points:[{x,y}]}]}.
    # Accept it only when it contains drawable point/value data, not just a title.
    series = parsed.get("series") or parsed.get("datasets") or parsed.get("traces")
    if isinstance(series, dict):
        series = list(series.values())
    has_series_data = False
    if isinstance(series, list):
        for item in series:
            if not isinstance(item, dict):
                continue
            points = item.get("points") or item.get("data_points") or item.get("data")
            values = item.get("values") or item.get("y") or item.get("y_values")
            if (isinstance(points, list) and len(points) >= 2) or (isinstance(values, list) and len(values) >= 2):
                has_series_data = True
                break
    root_points = parsed.get("points") or parsed.get("data_points")
    root_values = parsed.get("values") or parsed.get("y_values") or parsed.get("y")
    has_root_data = (isinstance(root_points, list) and len(root_points) >= 2) or (isinstance(root_values, list) and len(root_values) >= 2)
    if has_series_data or has_root_data:
        return {
            "graph": parsed,
            "assumption": parsed.get("assumption") or parsed.get("description") or "",
            "source_endpoints": parsed.get("source_endpoints") if isinstance(parsed.get("source_endpoints"), dict) else {},
        }
    # Older responses may put graph data at the root with an explicit envelope.
    if any(key in parsed for key in ("source_endpoints", "assumption")) and any(key in parsed for key in ("series", "points", "values", "x_axis")):
        return {"graph": parsed, "assumption": parsed.get("assumption", ""), "source_endpoints": parsed.get("source_endpoints", {})}
    return None


def _graph_object_value(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _format_estimate_number(value: Any) -> str:
    try:
        number = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _serialized_graph_to_user_markdown(parsed: dict[str, Any]) -> str:
    """Turn a valid internal graph envelope into readable Russian Markdown."""
    graph = parsed.get("graph") or parsed.get("graph_payload")
    graph = graph if isinstance(graph, dict) else parsed
    title = str(graph.get("title") or graph.get("name") or "График").strip()
    assumption = str(parsed.get("assumption") or graph.get("description") or "").strip()
    x_axis = graph.get("x_axis") if isinstance(graph.get("x_axis"), dict) else graph.get("xAxis") if isinstance(graph.get("xAxis"), dict) else {}
    y_axis = graph.get("y_axis") if isinstance(graph.get("y_axis"), dict) else graph.get("yAxis") if isinstance(graph.get("yAxis"), dict) else {}
    x_labels = _graph_object_value(x_axis, "values", "labels", "categories")
    x_labels = x_labels if isinstance(x_labels, list) else []
    graph_unit = str(graph.get("units") or graph.get("unit") or "").strip()
    y_label = str(_graph_object_value(y_axis, "label", "title", "unit") or graph_unit or "Значение").strip()
    if y_axis.get("unit") and str(y_axis.get("unit")) not in y_label:
        y_label = f"{y_label}, {y_axis['unit']}" if y_label != "Значение" else str(y_axis["unit"])

    series = graph.get("series") or graph.get("datasets") or graph.get("traces") or []
    if isinstance(series, dict):
        series = list(series.values())
    first_series = next((item for item in series if isinstance(item, dict)), {}) if isinstance(series, list) else {}
    values = _graph_object_value(first_series, "values", "y", "y_values")
    points = first_series.get("points") or first_series.get("data_points") or []
    if isinstance(points, list) and not x_labels:
        point_labels = [
            point.get("x", point.get("label", point.get("name", f"Точка {index + 1}")))
            for index, point in enumerate(points)
            if isinstance(point, dict)
        ]
        if point_labels:
            x_labels = point_labels
        else:
            x_labels = [point[0] for point in points if isinstance(point, (list, tuple)) and len(point) >= 2]
    if not isinstance(values, list) and isinstance(points, list):
        values = [point.get("y", point.get("value")) for point in points if isinstance(point, dict)]
        if not values:
            values = [point[1] for point in points if isinstance(point, (list, tuple)) and len(point) >= 2]
    if not isinstance(values, list):
        values = _graph_object_value(graph, "values", "y_values", "y")
    values = values if isinstance(values, list) else []

    if len(x_labels) != len(values):
        x_labels = [f"Точка {index + 1}" for index in range(len(values))]
    series_label = str(first_series.get("label") or first_series.get("name") or "").strip()
    if y_label == "Значение" and series_label:
        y_label = series_label

    output = [f"### {title}"]
    if assumption:
        # Keep the claim, but not the model's Python/JSON wrapper punctuation.
        output.append(assumption.rstrip(" .;" ) + ".")
    is_interpolation = bool(re.search(r"интерпол|interpolat|расчетн|расчётн|estimate|оценоч", " ".join((assumption, str(graph.get("description") or ""))), re.IGNORECASE))
    assumption_already_states_estimate = bool(
        re.search(r"расчетн|расчётн|estimate|оценоч", assumption, re.IGNORECASE)
        and re.search(r"не\s+фактич|not\s+(?:actual|observed)|не\s+наблюдал", assumption, re.IGNORECASE)
    )
    if is_interpolation and values and not assumption_already_states_estimate:
        output.append("Промежуточные значения — расчётные оценки, а не фактические котировки или измерения.")

    if values:
        measure_label = str(y_axis.get("unit") or y_label).strip()
        output.append(f"**Значения по дням ({measure_label.lower()}):**")
        output.append("\n".join(
            f"- **{str(x_labels[index])}:** {_format_estimate_number(value)}"
            for index, value in enumerate(values)
        ))

    endpoints = parsed.get("source_endpoints")
    if isinstance(endpoints, dict):
        endpoint_values = endpoints.get("values")
    else:
        endpoint_values = None
    if isinstance(endpoint_values, list) and len(endpoint_values) >= 2 and len(values) > 2 and is_interpolation:
        try:
            start_number = float(str(endpoint_values[0]).replace(",", "."))
            end_number = float(str(endpoint_values[-1]).replace(",", "."))
        except (TypeError, ValueError):
            start_number = end_number = None
        if start_number is not None and end_number is not None:
            start = _format_estimate_number(start_number)
            end = _format_estimate_number(end_number)
            intervals = len(values) - 1
            step = _format_estimate_number((end_number - start_number) / intervals)
            step_unit = str(y_axis.get("unit") or "").strip()
            unit_phrase = f" {step_unit}" if step_unit else ""
            output.append(f"Шаг линейной интерполяции: ({end} − {start}) / {intervals} ≈ {step}{unit_phrase} за интервал.")

    if len(output) == 1:
        description = str(graph.get("description") or parsed.get("summary") or "График построен по заданным данным.").strip()
        output.append(description)
    return "\n\n".join(output)


def _repair_graph_text_answer(answer: str, current_request: str, render_blocks: Any) -> tuple[str, bool]:
    """Replace a contradictory 'no intermediate points' explanation for a weekly endpoint chart."""
    text = str(answer or "").strip()
    lowered = text.lower().replace("ё", "е")
    contradiction = bool(re.search(
        r"(?:промежуточн\w*\s+(?:значени\w*|точк\w*)\s+(?:не\s+(?:указан\w*|задан\w*|приведен\w*|показан\w*)|отсутств\w*)|"
        r"intermediate\s+(?:values|points)\s+(?:are\s+)?(?:not\s+(?:specified|provided|shown)|missing)|"
        r"only\s+(?:the\s+)?(?:start|beginning)\s+and\s+(?:end|ending)\s+(?:points|values))",
        lowered, re.IGNORECASE,
    ))
    if not contradiction:
        return text, False
    blocks = render_blocks if isinstance(render_blocks, list) else []
    has_graph = any(isinstance(block, dict) and str(block.get("type") or block.get("artifact_type") or block.get("renderer") or "").lower() in {"graph", "chart", "plot", "graphblock"} for block in blocks)
    if not has_graph:
        return text, False
    combined = " ".join((str(current_request or ""), text)).lower().replace("ё", "е")
    if not re.search(r"(?:недел\w*|\bweek(?:ly)?\b)", combined, re.IGNORECASE):
        return text, False
    range_pattern = re.compile(
        r"(?i)(?:\b(?:с|от|from)\s*)"
        r"(-?\d+(?:[.,]\d+)?)\s*(?:грн\.?|uah|usd|eur|€|\$|доллар\w*|дол\.?|баррел\w*)?\s*"
        r"(?:до|to|по|through)\s*"
        r"(-?\d+(?:[.,]\d+)?)\s*(грн\.?|uah|usd|eur|€|\$|доллар\w*|дол\.?|баррел\w*)?"
    )
    match = range_pattern.search(combined)
    if not match:
        return text, False
    try:
        start_value = float(match.group(1).replace(",", "."))
        end_value = float(match.group(2).replace(",", "."))
    except (TypeError, ValueError):
        return text, False

    labels = ["Начало недели", "День 2", "День 3", "День 4", "День 5", "День 6", "Конец недели"]
    values = [round(start_value + (end_value - start_value) * index / 6, 2) for index in range(7)]
    values[0], values[-1] = start_value, end_value
    unit_context = " ".join((current_request, text))
    if re.search(r"баррел", unit_context, re.IGNORECASE):
        unit = "долларов за баррель"
        y_label = "Цена нефти"
    else:
        unit = str(match.group(3) or "единиц")
        y_label = "Значение"
    rendered = [
        f"За неделю {y_label.lower()} изменяется с {_format_estimate_number(start_value)} до {_format_estimate_number(end_value)} {unit}.",
        "Промежуточные точки рассчитаны линейной интерполяцией: это оценки, а не фактические измерения или котировки.",
        "**Расчётные значения по дням:**",
    ]
    rendered.append("\n".join(
        f"- **{label}:** {_format_estimate_number(value)}"
        for label, value in zip(labels, values)
    ))
    interval_step = (end_value - start_value) / 6
    rendered.append(
        f"Шаг между соседними точками: ({_format_estimate_number(end_value)} − {_format_estimate_number(start_value)}) / 6 ≈ {_format_estimate_number(interval_step)} {unit} за день."
    )
    return "\n\n".join(rendered), True


def _sanitize_graph_dump_in_answer(answer: str, render_blocks: Any) -> tuple[str, bool]:
    """Hide serialized graph dictionaries and keep their data in GraphBlock."""
    blocks = render_blocks if isinstance(render_blocks, list) else []
    parsed = _parse_serialized_graph_answer(answer)
    graph_data: dict[str, Any] | None = None
    clean_text = _serialized_graph_to_user_markdown(parsed) if parsed else str(answer or "").strip()
    changed = bool(parsed and clean_text != str(answer or "").strip())
    if parsed:
        candidate_graph = parsed.get("graph") or parsed.get("graph_payload")
        if isinstance(candidate_graph, dict):
            nested = candidate_graph.get("payload")
            graph_data = dict(nested) if isinstance(nested, dict) else dict(candidate_graph)

    if not changed:
        # A malformed answer field can coexist with a serialized graph in a text
        # render block. Recover the graph data and replace that text block too.
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type") or block.get("artifact_type") or block.get("renderer") or "text").lower()
            if kind not in {"text", "markdown", "message", "message_text", "message_textblock", "messagetextblock", "answer"}:
                continue
            candidate = next((block.get(key) for key in ("content", "text", "markdown") if isinstance(block.get(key), str) and block.get(key).strip()), "")
            parsed_block = _parse_serialized_graph_answer(candidate)
            if parsed_block:
                clean_text = _serialized_graph_to_user_markdown(parsed_block)
                changed = True
                candidate_graph = parsed_block.get("graph") or parsed_block.get("graph_payload")
                if isinstance(candidate_graph, dict):
                    nested = candidate_graph.get("payload")
                    graph_data = dict(nested) if isinstance(nested, dict) else dict(candidate_graph)
                break

    if changed:
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type") or block.get("artifact_type") or block.get("renderer") or "text").lower()
            if kind in {"text", "markdown", "message", "message_text", "message_textblock", "messagetextblock", "answer"}:
                candidate = next((block.get(key) for key in ("content", "text", "markdown") if isinstance(block.get(key), str) and block.get(key).strip()), "")
                if _parse_serialized_graph_answer(candidate):
                    for key in ("content", "text", "markdown", "display_text"):
                        if key in block:
                            block[key] = clean_text
                    if isinstance(block.get("payload"), dict):
                        for key in ("content", "text", "markdown", "display_text", "answer", "summary"):
                            if key in block["payload"]:
                                block["payload"][key] = clean_text
            elif kind in {"graph", "chart", "plot", "graphblock"}:
                # Attach machine data only if the model returned an empty renderer
                # shell. Never overwrite an already populated GraphBlock payload.
                payload = block.get("payload")
                payload = dict(payload) if isinstance(payload, dict) else {}
                graph_registration = get_web_renderer_registration("graph") or {}
                graph_payload_keys = graph_registration.get("payload_keys", [])
                if not isinstance(graph_payload_keys, (list, tuple, set)):
                    graph_payload_keys = []
                graph_payload_keys = tuple(graph_payload_keys) + (
                    "series", "datasets", "traces", "curves", "points", "data_points",
                    "coordinates", "x", "y", "z", "x_values", "y_values", "z_values",
                    "categories", "labels", "data_table", "matrix", "axes", "representation",
                    "chart_type", "visualization", "graph_type", "plot_type", "fn", "function",
                    "expression", "equation", "formula", "math_expression", "mathematical_expression",
                    "surface", "surface_grid", "surface_function", "surface_equation", "surface_formula",
                    "z_function", "z_expression", "spheres", "objects_3d", "objects3d", "objects",
                    "shapes", "shape", "meshes", "mesh", "geometry", "scene", "vertices", "edges",
                    "faces", "triangles", "indices", "polygons", "normals", "isosurfaces", "volumes",
                    "slices", "paths", "lines", "vectors", "orbits", "trajectories", "animation",
                )
                has_payload_data = any(
                    key in payload and payload.get(key) not in (None, "", [], {})
                    for key in graph_payload_keys
                )
                if graph_data and not has_payload_data:
                    merged = dict(graph_data)
                    merged.update({key: value for key, value in payload.items() if key not in merged})
                    block["payload"] = merged
                    block.setdefault("title", str(merged.get("title") or "График"))
                    block.setdefault("renderer", "GraphBlock")
                    block.setdefault("viewer", "GraphBlock")
                elif payload:
                    block["payload"] = payload
                # Drop an explanation/caption only when it is itself a serialized
                # graph object; preserve ordinary explanatory text.
                for key in ("explanation", "render_explanation", "what_it_shows", "caption"):
                    field_value = block.get(key)
                    if isinstance(field_value, str) and _parse_serialized_graph_answer(field_value):
                        block.pop(key, None)
                payload = block.get("payload")
                if isinstance(payload, dict):
                    for key in ("explanation", "render_explanation", "what_it_shows", "caption"):
                        field_value = payload.get(key)
                        if isinstance(field_value, str) and _parse_serialized_graph_answer(field_value):
                            payload.pop(key, None)
    return clean_text, changed


class _AprilHtmlTableParser(HTMLParser):
    """Small, dependency-free parser for model-returned HTML tables.

    The parser only reads table structure; it never executes markup or forwards HTML
    to the browser. Colspans are expanded into empty grid cells so the existing
    TableBlock can display compact tables (including an 18-column periodic table).
    """
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.header_rows: list[bool] = []
        self._row: list[str] | None = None
        self._cell_parts: list[str] | None = None
        self._cell_span = 1
        self._cell_is_header = False
        self._row_has_header = False
        self._table_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        attr = {str(key).lower(): value for key, value in attrs}
        if name == "table":
            self._table_depth += 1
        if self._table_depth <= 0:
            return
        if name == "tr":
            self._row = []
            self._row_has_header = False
        elif name in {"th", "td"} and self._row is not None:
            self._cell_parts = []
            self._cell_is_header = name == "th"
            if self._cell_is_header:
                self._row_has_header = True
            try:
                self._cell_span = max(1, min(36, int(attr.get("colspan") or 1)))
            except (TypeError, ValueError, OverflowError):
                self._cell_span = 1
        elif name == "br" and self._cell_parts is not None:
            self._cell_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._cell_parts is not None:
            self._cell_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self._table_depth <= 0:
            return
        if name in {"th", "td"} and self._cell_parts is not None and self._row is not None:
            value = "".join(self._cell_parts)
            lines = [re.sub(r"[\t\r ]+", " ", part).strip() for part in value.split("\n")]
            value = "\n".join(part for part in lines if part)
            self._row.append(value)
            for _ in range(self._cell_span - 1):
                self._row.append("")
            self._cell_parts = None
            self._cell_span = 1
            self._cell_is_header = False
        elif name == "tr" and self._row is not None:
            if self._row and any(cell.strip() for cell in self._row):
                self.rows.append(self._row)
                self.header_rows.append(self._row_has_header)
            self._row = None
            self._row_has_header = False
        elif name == "table":
            self._table_depth -= 1


def _extract_html_table_blocks(answer: str) -> tuple[str, list[dict[str, Any]]]:
    """Recover real table payloads from literal HTML emitted inside a text block.

    Returns the explanatory prose with table markup removed and zero or more
    renderer-ready table blocks. Empty or malformed markup is left untouched.
    """
    if not isinstance(answer, str) or "<table" not in answer.lower():
        return answer, []
    matches = list(re.finditer(r"<table\b[^>]*>.*?</table\s*>", answer, flags=re.IGNORECASE | re.DOTALL))
    if not matches:
        return answer, []
    blocks: list[dict[str, Any]] = []
    for index, match in enumerate(matches[:4], 1):
        source = match.group(0)
        parser = _AprilHtmlTableParser()
        try:
            parser.feed(source)
            parser.close()
        except Exception:
            continue
        rows = parser.rows
        if not rows:
            continue
        width = max((len(row) for row in rows), default=0)
        if width < 1:
            continue
        # Avoid pathological model markup creating huge browser tables.
        width = min(width, 36)
        rows = [list(row[:width]) + [""] * max(0, width - len(row)) for row in rows]
        header_flags = list(parser.header_rows[:len(rows)])
        # Periodic-table HTML sometimes starts with a single <th colspan="18">
        # title. It is a title row, not a data row or 18-column header; drop it
        # while retaining the next actual group/header row when present.
        title_only_header_rows = {
            i for i, (row, is_header) in enumerate(zip(rows, header_flags))
            if width > 2 and i == 0 and is_header and sum(1 for cell in row if str(cell).strip()) == 1
        }
        if title_only_header_rows:
            rows = [row for i, row in enumerate(rows) if i not in title_only_header_rows]
            header_flags = [flag for i, flag in enumerate(header_flags) if i not in title_only_header_rows]
        headers = [f"Группа {column}" for column in range(1, width + 1)] if width == 18 else [f"Столбец {column}" for column in range(1, width + 1)]
        # When a real header row exists, preserve the labels instead of synthesizing them.
        header_index = next((
            i for i, is_header in enumerate(header_flags)
            if is_header and i < len(rows) and (sum(1 for cell in rows[i] if str(cell).strip()) >= 2 or width <= 2)
        ), None)
        if header_index is not None and header_index < len(rows):
            headers = [str(cell or f"Столбец {i + 1}") for i, cell in enumerate(rows[header_index])]
            rows = [row for i, row in enumerate(rows) if i != header_index]
        if not rows:
            continue
        is_periodic = width == 18 and any(re.search(r"\b(?:Водород|Гелий|Hydrogen|Helium)\b", cell, re.IGNORECASE) for row in rows for cell in row)
        title = "Периодическая таблица химических элементов" if is_periodic else ("Таблица из ответа" if len(matches) == 1 else f"Таблица {index} из ответа")
        payload = {
            "type": "table",
            "artifact_type": "table",
            "title": title,
            "caption": "Каждая ячейка сохранена как отдельная ячейка таблицы." if is_periodic else "Таблица восстановлена из структурной HTML-разметки ответа.",
            "headers": headers,
            "columns": headers,
            "rows": rows,
            "column_roles": [],
            "cell_roles": [],
            "width_policy": "adaptive",
            "wrap": True,
            "download": True,
            "table_schema": "april.table.scene.v3",
            "recovery_source": "provider_html_table_to_canonical_tableblock",
        }
        blocks.append({
            "type": "table",
            "artifact_type": "table",
            "renderer": "TableBlock",
            "viewer": "TableBlock",
            "title": title,
            "payload": payload,
            "table": payload,
            "source_room": "C_TABLE_ROOM",
            "integrity_repaired": True,
            "explanation": "Таблица показана отдельным интерактивным блоком; её можно сортировать, скачать в CSV или поделиться ею через меню действий.",
            "step_index": 1,
        })
    if not blocks:
        return answer, []
    prose = answer
    for match in reversed(matches):
        prose = prose[:match.start()] + "\n" + prose[match.end():]
    prose = re.sub(r"\n{3,}", "\n\n", prose).strip()
    if not prose:
        prose = "Готово — таблица вынесена в отдельный табличный блок ниже."
    return prose, blocks

def _apr_timing_log(stage: str, started: float | None = None, **fields: Any) -> None:
    """Low-overhead diagnostic timing; logging must never affect the request path."""
    try:
        payload = {"component": "premium_executor", "stage": stage}
        if started is not None:
            payload["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        payload.update(fields)
        print("[APRIL_TIMING] " + json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str), flush=True)
    except Exception:
        pass

def _apr_diag_ref(value: Any) -> str:
    """One-way short reference for joining logs without exposing raw user IDs."""
    try:
        raw = str(value or "").strip()
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10] if raw else ""
    except Exception:
        return ""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _localized_video_status(language: Any, status: str, **values: Any) -> str:
    """Static, zero-network localization for video workflow status messages."""
    key = _text(language).lower().replace("_", "-").split("-", 1)[0]
    if key == "ua":
        key = "uk"
    messages = {
        "pending": {
            "es": "Estoy generando el vídeo y preparando el MP4. Esto puede tardar unos minutos.",
            "de": "Ich erstelle das Video und bereite die MP4-Datei vor. Das kann einige Minuten dauern.",
            "fr": "Je génère la vidéo et prépare le MP4. Cela peut prendre quelques minutes.",
            "it": "Sto generando il video e preparando il file MP4. Potrebbero volerci alcuni minuti.",
            "pl": "Generuję wideo i przygotowuję plik MP4. Może to potrwać kilka minut.",
            "pt": "Estou a gerar o vídeo e a preparar o MP4. Isto pode demorar alguns minutos.",
            "nl": "Ik genereer de video en bereid het MP4-bestand voor. Dit kan enkele minuten duren.",
        },
        "edit_success": {
            "es": "Listo: el vídeo original se editó según lo solicitado. El archivo MP4 se guardó en los artefactos de esta conversación.",
            "de": "Fertig: Das Originalvideo wurde wie gewünscht bearbeitet. Die MP4-Datei wurde in den Artefakten dieses Chats gespeichert.",
            "fr": "Terminé : la vidéo d’origine a été modifiée comme demandé. Le fichier MP4 est enregistré dans les artefacts de cette conversation.",
            "it": "Fatto: il video originale è stato modificato come richiesto. Il file MP4 è stato salvato negli artefatti di questa conversazione.",
            "pl": "Gotowe: oryginalny film został zmodyfikowany zgodnie z prośbą. Plik MP4 zapisano w artefaktach tej rozmowy.",
            "pt": "Concluído: o vídeo original foi editado conforme solicitado. O ficheiro MP4 foi guardado nos artefactos desta conversa.",
            "nl": "Klaar: de oorspronkelijke video is aangepast zoals gevraagd. Het MP4-bestand is opgeslagen bij de artefacten van dit gesprek.",
        },
        "default_success": {
            "es": "Listo: el vídeo dura {duration} s. No indicaste una duración, así que usé el valor predeterminado de 3 s. Para el próximo vídeo, indica la duración en tu solicitud, por ejemplo, «crea un vídeo de 15 segundos». El máximo actual es {limit} s.",
            "de": "Fertig: Das Video dauert {duration} s. Du hast keine Dauer angegeben, daher habe ich den Standardwert von 3 s verwendet. Gib beim nächsten Video die gewünschte Dauer an, zum Beispiel „Erstelle ein 15-Sekunden-Video“. Das aktuelle Maximum beträgt {limit} s.",
            "fr": "Terminé : la vidéo dure {duration} s. Aucune durée n’était indiquée ; j’ai donc utilisé la valeur par défaut de 3 s. Pour la prochaine vidéo, précise la durée dans ta demande, par exemple « crée une vidéo de 15 secondes ». Le maximum actuel est de {limit} s.",
            "it": "Fatto: il video dura {duration} s. Non hai indicato una durata, quindi ho usato il valore predefinito di 3 s. Per il prossimo video, specifica la durata nella richiesta, ad esempio «crea un video di 15 secondi». Il limite attuale è {limit} s.",
            "pl": "Gotowe: film trwa {duration} s. Nie podano czasu trwania, więc użyto domyślnej wartości 3 s. Przy następnym filmie podaj długość w prośbie, na przykład „utwórz film 15-sekundowy”. Obecny limit to {limit} s.",
            "pt": "Concluído: o vídeo tem {duration} s. Não indicaste a duração, por isso usei o valor predefinido de 3 s. No próximo vídeo, indica a duração no pedido, por exemplo, «cria um vídeo de 15 segundos». O limite atual é {limit} s.",
            "nl": "Klaar: de video duurt {duration} s. Je had geen duur opgegeven, dus ik heb de standaardduur van 3 s gebruikt. Vermeld bij je volgende video de gewenste duur, bijvoorbeeld ‘maak een video van 15 seconden’. De huidige limiet is {limit} s.",
        },
        "success": {
            "es": "Vídeo creado: {duration} s. El archivo MP4 se ha guardado en los artefactos de esta conversación.",
            "de": "Video erstellt: {duration} s. Die MP4-Datei wurde in den Artefakten dieses Chats gespeichert.",
            "fr": "Vidéo créée : {duration} s. Le fichier MP4 est enregistré dans les artefacts de cette conversation.",
            "it": "Video creato: {duration} s. Il file MP4 è stato salvato negli artefatti di questa conversazione.",
            "pl": "Wideo zostało utworzone: {duration} s. Plik MP4 zapisano w artefaktach tej rozmowy.",
            "pt": "Vídeo criado: {duration} s. O ficheiro MP4 foi guardado nos artefactos desta conversa.",
            "nl": "Video gemaakt: {duration} s. Het MP4-bestand is opgeslagen bij de artefacten van dit gesprek.",
        },
        "generic_failure": {
            "es": "No se pudo completar la operación de vídeo. No se generó ningún archivo MP4, por lo que April no mostrará una tarjeta de descarga ficticia. Comprueba el archivo original o el proveedor de vídeo y vuelve a intentarlo.",
            "de": "Der Videovorgang ist fehlgeschlagen. Es wurde keine MP4-Datei erstellt, daher zeigt April keine Platzhalter-Downloadkarte an. Prüfe die Quelldatei oder den Videodienst und versuche es erneut.",
            "fr": "L’opération vidéo a échoué. Aucun fichier MP4 n’a été créé ; April n’affichera donc pas de fausse carte de téléchargement. Vérifiez le fichier source ou le fournisseur vidéo, puis réessayez.",
            "it": "L’operazione video non è riuscita. Non è stato creato alcun file MP4, quindi April non mostrerà una scheda di download fittizia. Controlla il file sorgente o il provider video e riprova.",
            "pl": "Operacja wideo nie powiodła się. Nie utworzono pliku MP4, więc April nie pokaże fikcyjnej karty pobierania. Sprawdź plik źródłowy lub dostawcę wideo i spróbuj ponownie.",
            "pt": "A operação de vídeo falhou. Não foi criado qualquer ficheiro MP4, por isso a April não mostrará um cartão de transferência fictício. Verifica o ficheiro de origem ou o fornecedor de vídeo e tenta novamente.",
            "nl": "De videoverwerking is mislukt. Er is geen MP4-bestand gemaakt, dus April toont geen fictieve downloadkaart. Controleer het bronbestand of de videoprovider en probeer het opnieuw.",
        },
        "wallet_not_enabled": {
            "es": "Primero activa la cartera de vídeo independiente en tu perfil. No necesitas Premium para hacerlo.",
            "de": "Aktiviere zuerst das separate Videoguthaben in deinem Profil. Dafür ist Premium nicht erforderlich.",
            "fr": "Activez d’abord le portefeuille vidéo séparé dans votre profil. Premium n’est pas nécessaire.",
            "it": "Attiva prima il portafoglio video separato nel tuo profilo. Non serve Premium.",
            "pl": "Najpierw włącz osobny portfel wideo w swoim profilu. Nie wymaga to Premium.",
            "pt": "Ativa primeiro a carteira de vídeo separada no teu perfil. Não precisas de Premium.",
            "nl": "Schakel eerst de afzonderlijke videowallet in je profiel in. Daarvoor is Premium niet nodig.",
        },
        "wallet_insufficient": {
            "es": "No hay fondos suficientes en la cartera de vídeo independiente. Recárgala en tu perfil y vuelve a intentarlo; no necesitas comprar Premium.",
            "de": "Das separate Videoguthaben reicht nicht aus. Lade es in deinem Profil auf und versuche es erneut; Premium musst du nicht kaufen.",
            "fr": "Le solde du portefeuille vidéo séparé est insuffisant. Rechargez-le dans votre profil et réessayez ; vous n’avez pas besoin d’acheter Premium.",
            "it": "Il saldo del portafoglio video separato è insufficiente. Ricaricalo dal profilo e riprova; non devi acquistare Premium.",
            "pl": "Na osobnym portfelu wideo brakuje środków. Doładuj go w profilu i spróbuj ponownie; nie musisz kupować Premium.",
            "pt": "O saldo da carteira de vídeo separada é insuficiente. Carrega-a no teu perfil e tenta novamente; não precisas de comprar Premium.",
            "nl": "Er staat te weinig saldo op de afzonderlijke videowallet. Waardeer deze op in je profiel en probeer het opnieuw; je hoeft geen Premium te kopen.",
        },
        "rights_not_confirmed": {
            "es": "La generación de vídeo no está disponible temporalmente porque el servidor aún no ha confirmado los derechos de uso comercial del proveedor.",
            "de": "Die Videogenerierung ist vorübergehend nicht verfügbar, da die kommerziellen Nutzungsrechte des Anbieters auf dem Server noch nicht bestätigt wurden.",
            "fr": "La génération vidéo est temporairement indisponible, car les droits d’utilisation commerciale du fournisseur ne sont pas encore confirmés sur le serveur.",
            "it": "La generazione video non è temporaneamente disponibile perché il server non ha ancora confermato i diritti di uso commerciale del provider.",
            "pl": "Generowanie wideo jest tymczasowo niedostępne, ponieważ serwer nie potwierdził jeszcze praw dostawcy do użytku komercyjnego.",
            "pt": "A geração de vídeo está temporariamente indisponível porque o servidor ainda não confirmou os direitos de utilização comercial do fornecedor.",
            "nl": "Videogeneratie is tijdelijk niet beschikbaar omdat de server de commerciële gebruiksrechten van de provider nog niet heeft bevestigd.",
        },
        "api_key_missing": {
            "es": "La clave API del proveedor de vídeo no está configurada en el servidor. Recargar el saldo no ayudará hasta que se configure el proveedor.",
            "de": "Der API-Schlüssel des Videodienstes ist auf dem Server nicht eingerichtet. Eine Aufladung hilft erst, wenn der Anbieter konfiguriert wurde.",
            "fr": "La clé API du fournisseur vidéo n’est pas configurée sur le serveur. Un rechargement ne servira à rien tant que le fournisseur ne sera pas configuré.",
            "it": "La chiave API del provider video non è configurata sul server. Ricaricare il saldo non servirà finché il provider non sarà configurato.",
            "pl": "Klucz API dostawcy wideo nie jest skonfigurowany na serwerze. Doładowanie nie pomoże, dopóki dostawca nie zostanie skonfigurowany.",
            "pt": "A chave da API do fornecedor de vídeo não está configurada no servidor. Carregar o saldo não ajudará até que o fornecedor seja configurado.",
            "nl": "De API-sleutel van de videoprovider is niet ingesteld op de server. Opwaarderen helpt niet totdat de provider is geconfigureerd.",
        },
        "cost_not_configured": {
            "es": "El coste de los créditos del proveedor de vídeo no está configurado. La generación se detuvo para evitar un cobro incorrecto.",
            "de": "Die Kosten der Videocredits sind nicht konfiguriert. Die Erstellung wurde gestoppt, um eine falsche Abbuchung zu vermeiden.",
            "fr": "Le coût des crédits du fournisseur vidéo n’est pas configuré. La génération a été arrêtée afin d’éviter une facturation incorrecte.",
            "it": "Il costo dei crediti del provider video non è configurato. La generazione è stata interrotta per evitare un addebito errato.",
            "pl": "Koszt kredytów dostawcy wideo nie jest skonfigurowany. Generowanie zatrzymano, aby uniknąć błędnego obciążenia.",
            "pt": "O custo dos créditos do fornecedor de vídeo não está configurado. A geração foi interrompida para evitar uma cobrança incorreta.",
            "nl": "De kosten van de videoprovidercredits zijn niet ingesteld. Het genereren is gestopt om een onjuiste afschrijving te voorkomen.",
        },
        "wallet_auth_required": {
            "es": "Se necesita una cuenta de April autenticada para comprar y utilizar créditos de vídeo.",
            "de": "Zum Kaufen und Verwenden von Videocredits ist ein authentifiziertes April-Konto erforderlich.",
            "fr": "Un compte April authentifié est nécessaire pour acheter et utiliser des crédits vidéo.",
            "it": "Per acquistare e utilizzare crediti video è necessario un account April autenticato.",
            "pl": "Do zakupu i wykorzystania kredytów wideo wymagane jest uwierzytelnione konto April.",
            "pt": "É necessária uma conta April autenticada para comprar e utilizar créditos de vídeo.",
            "nl": "Je hebt een geverifieerd April-account nodig om videocredits te kopen en te gebruiken.",
        },
        "duration_unsupported": {
            "es": "No pude interpretar con seguridad esa duración. Indica un número y una unidad, por ejemplo, «15 segundos» o «1 minuto». No se envió ningún trabajo de vídeo ni se descontó saldo.",
            "de": "Ich konnte diese Dauer nicht eindeutig erkennen. Gib bitte eine Zahl mit Einheit an, zum Beispiel „15 Sekunden“ oder „1 Minute“. Es wurde kein Videoauftrag gesendet und kein Guthaben abgezogen.",
            "fr": "Je n’ai pas pu interpréter cette durée avec certitude. Indiquez un nombre et une unité, par exemple « 15 secondes » ou « 1 minute ». Aucune tâche vidéo n’a été envoyée et aucun solde n’a été débité.",
            "it": "Non sono riuscita a interpretare con certezza la durata. Indica un numero e un’unità, ad esempio «15 secondi» o «1 minuto». Non è stato inviato alcun lavoro video e non è stato addebitato credito.",
            "pl": "Nie udało się jednoznacznie odczytać czasu trwania. Podaj liczbę i jednostkę, na przykład „15 sekund” lub „1 minuta”. Nie wysłano zadania wideo ani nie pobrano środków.",
            "pt": "Não consegui interpretar a duração com segurança. Indica um número e uma unidade, por exemplo, «15 segundos» ou «1 minuto». Não foi enviado nenhum trabalho de vídeo nem foi debitado saldo.",
            "nl": "Ik kon de opgegeven duur niet betrouwbaar interpreteren. Vermeld een getal en een eenheid, bijvoorbeeld ‘15 seconden’ of ‘1 minuut’. Er is geen video-opdracht verzonden en er is geen saldo afgeschreven.",
        },
        "duration_limit": {
            "es": "La duración solicitada supera el límite actual. Un vídeo puede durar como máximo {limit} s. Elige una duración de {limit} s o menos; la solicitud no se envió al proveedor.",
            "de": "Die gewünschte Dauer überschreitet das aktuelle Limit. Ein Clip darf höchstens {limit} s lang sein. Wähle {limit} s oder weniger; die Anfrage wurde nicht an den Anbieter gesendet.",
            "fr": "La durée demandée dépasse la limite actuelle. Une vidéo peut durer au maximum {limit} s. Choisissez une durée de {limit} s ou moins ; la demande n’a pas été envoyée au fournisseur.",
            "it": "La durata richiesta supera il limite attuale. Un video può durare al massimo {limit} s. Scegli una durata pari o inferiore a {limit} s; la richiesta non è stata inviata al provider.",
            "pl": "Żądany czas przekracza obecny limit. Film może trwać maksymalnie {limit} s. Wybierz {limit} s lub mniej; żądanie nie zostało wysłane do dostawcy.",
            "pt": "A duração solicitada excede o limite atual. Um vídeo pode ter no máximo {limit} s. Escolhe {limit} s ou menos; o pedido não foi enviado ao fornecedor.",
            "nl": "De gevraagde duur overschrijdt de huidige limiet. Een video mag maximaal {limit} s duren. Kies {limit} s of korter; het verzoek is niet naar de provider verzonden.",
        },
        "provider_rejected": {
            "es": "El proveedor de vídeo rechazó la tarea por una restricción del plan o de los parámetros. Una generación fallida no debe consumir el saldo de vídeo.",
            "de": "Der Videodienst hat den Auftrag wegen einer Tarif- oder Parameterbeschränkung abgelehnt. Ein fehlgeschlagener Vorgang darf das Videoguthaben nicht belasten.",
            "fr": "Le fournisseur vidéo a refusé la tâche en raison d’une restriction liée au forfait ou aux paramètres. Un échec de génération ne doit pas débiter le solde vidéo.",
            "it": "Il provider video ha rifiutato il lavoro per una limitazione del piano o dei parametri. Una generazione non riuscita non deve consumare il saldo video.",
            "pl": "Dostawca wideo odrzucił zadanie z powodu ograniczeń planu lub parametrów. Nieudane generowanie nie powinno obciążać salda wideo.",
            "pt": "O fornecedor de vídeo rejeitou a tarefa devido a uma restrição do plano ou dos parâmetros. Uma geração falhada não deve consumir o saldo de vídeo.",
            "nl": "De videoprovider heeft de taak geweigerd vanwege een abonnements- of parameterbeperking. Een mislukte generatie mag geen videogeld kosten.",
        },
        "provider_credits_insufficient": {
            "es": "El saldo del proveedor Magic Hour no tiene créditos suficientes. No se descontará el saldo de vídeo del usuario por una tarea fallida.",
            "de": "Das Magic-Hour-Anbieterguthaben reicht nicht aus. Bei einem fehlgeschlagenen Auftrag wird dem Nutzer kein Videoguthaben abgezogen.",
            "fr": "Le solde du fournisseur Magic Hour est insuffisant. Le solde vidéo de l’utilisateur ne sera pas débité pour une tâche échouée.",
            "it": "Il saldo del provider Magic Hour non ha crediti sufficienti. Il saldo video dell’utente non verrà addebitato per un’attività non riuscita.",
            "pl": "Saldo dostawcy Magic Hour nie wystarcza. Za nieudane zadanie środki z portfela wideo użytkownika nie zostaną pobrane.",
            "pt": "O saldo do fornecedor Magic Hour não tem créditos suficientes. O saldo de vídeo do utilizador não será debitado por uma tarefa falhada.",
            "nl": "Het Magic Hour-providersaldo bevat onvoldoende credits. Bij een mislukte taak wordt geen videogeld van de gebruiker afgeschreven.",
        },
        "test_account_not_allowed": {
            "es": "El modo de prueba de vídeo está activado, pero esta cuenta de April no está en la lista de cuentas de prueba autorizadas.",
            "de": "Der Video-Testmodus ist aktiviert, aber dieses April-Konto steht nicht auf der Liste der zugelassenen Testkonten.",
            "fr": "Le mode de test vidéo est activé, mais ce compte April ne figure pas dans la liste des comptes de test autorisés.",
            "it": "La modalità di test video è attiva, ma questo account April non è nell’elenco degli account di test autorizzati.",
            "pl": "Tryb testowy wideo jest włączony, ale tego konta April nie ma na liście dozwolonych kont testowych.",
            "pt": "O modo de teste de vídeo está ativo, mas esta conta April não consta da lista de contas de teste autorizadas.",
            "nl": "De videotestmodus is ingeschakeld, maar dit April-account staat niet op de lijst met toegestane testaccounts.",
        },
        "test_cost_not_configured": {
            "es": "Falta configurar la tarifa de cálculo de los créditos de vídeo de prueba en el servidor.",
            "de": "Der Abrechnungssatz für Video-Testcredits ist auf dem Server nicht eingerichtet.",
            "fr": "Le tarif de calcul des crédits vidéo de test n’est pas configuré sur le serveur.",
            "it": "Sul server non è configurata la tariffa di calcolo dei crediti video di prova.",
            "pl": "Na serwerze nie skonfigurowano stawki rozliczeniowej testowych kredytów wideo.",
            "pt": "A taxa de cálculo dos créditos de vídeo de teste não está configurada no servidor.",
            "nl": "Het afrekentarief voor videotestcredits is niet ingesteld op de server.",
        },
        "task_pending": {
            "es": "El proveedor aún está procesando la tarea. El importe sigue reservado; no la envíes de nuevo para evitar crear un duplicado.",
            "de": "Der Anbieter verarbeitet den Auftrag noch. Der Betrag bleibt reserviert; sende den Auftrag nicht erneut, um ein Duplikat zu vermeiden.",
            "fr": "Le fournisseur traite encore la tâche. Le montant reste réservé ; ne la soumettez pas à nouveau afin d’éviter un doublon.",
            "it": "Il provider sta ancora elaborando l’attività. L’importo resta riservato; non inviarla di nuovo per evitare un duplicato.",
            "pl": "Dostawca nadal przetwarza zadanie. Kwota pozostaje zarezerwowana; nie wysyłaj go ponownie, aby uniknąć duplikatu.",
            "pt": "O fornecedor ainda está a processar a tarefa. O valor permanece reservado; não a envies novamente para evitar uma duplicação.",
            "nl": "De provider verwerkt de taak nog. Het bedrag blijft gereserveerd; verstuur de taak niet opnieuw om een duplicaat te voorkomen.",
        },
        "generation_disabled": {
            "es": "La generación de vídeo está desactivada actualmente en la configuración del servidor.",
            "de": "Die Videogenerierung ist derzeit in der Serverkonfiguration deaktiviert.",
            "fr": "La génération vidéo est actuellement désactivée dans la configuration du serveur.",
            "it": "La generazione video è attualmente disattivata nella configurazione del server.",
            "pl": "Generowanie wideo jest obecnie wyłączone w konfiguracji serwera.",
            "pt": "A geração de vídeo está atualmente desativada na configuração do servidor.",
            "nl": "Videogeneratie is momenteel uitgeschakeld in de serverconfiguratie.",
        },
        "persist_failed": {
            "es": "El MP4 se generó, pero la base de datos no confirmó que el artefacto se guardara. April no adjuntará un enlace inaccesible. Comprueba la conexión con PostgreSQL y vuelve a intentarlo.",
            "de": "Die MP4-Datei wurde erstellt, aber die Datenbank hat die Speicherung des Artefakts nicht bestätigt. April hängt keinen nicht verfügbaren Link an. Prüfe die PostgreSQL-Verbindung und versuche es erneut.",
            "fr": "Le MP4 a été généré, mais la base de données n’a pas confirmé l’enregistrement de l’artefact. April ne joindra pas de lien inaccessible. Vérifiez la connexion PostgreSQL et réessayez.",
            "it": "Il file MP4 è stato generato, ma il database non ha confermato il salvataggio dell’artefatto. April non allegherà un link non accessibile. Controlla la connessione a PostgreSQL e riprova.",
            "pl": "Plik MP4 został wygenerowany, ale baza danych nie potwierdziła zapisania artefaktu. April nie dołączy niedostępnego linku. Sprawdź połączenie z PostgreSQL i spróbuj ponownie.",
            "pt": "O MP4 foi gerado, mas a base de dados não confirmou a gravação do artefacto. A April não anexará uma ligação inacessível. Verifica a ligação ao PostgreSQL e tenta novamente.",
            "nl": "Het MP4-bestand is gegenereerd, maar de database heeft het opslaan van het artefact niet bevestigd. April voegt geen ontoegankelijke link toe. Controleer de PostgreSQL-verbinding en probeer het opnieuw.",
        },
    }
    template = messages.get(status, {}).get(key, "")
    if not template:
        return ""
    try:
        return template.format(**values)
    except (KeyError, ValueError):
        return template




def _dialogue_thread_asset_descriptor(value: Any, default_role: str = "") -> dict[str, Any]:
    """Keep only compact, non-binary artifact metadata for dialogue continuity."""
    if isinstance(value, str):
        value = {"name": value}
    if not isinstance(value, dict):
        return {}
    allowed = (
        "filename", "name", "title", "kind", "type", "artifact_type", "output_type",
        "mime_type", "content_type", "media_type", "renderer", "viewer", "chart_type",
        "href", "uri", "target_url", "destination", "copy_action", "language",
        "graph_type", "asset_role", "source_type", "source_message_id", "asset_message_id",
        "asset_id", "artifact_id", "id", "ref", "url", "path", "size_bytes", "sequence_index",
        "series_count", "point_count", "row_count", "column_count", "dimensions", "checksum",
        "topic_id", "branch_id", "parent_message_id", "origin_message_id", "artifact_family",
        "revision_of", "revision_chain_id", "revision_number", "revision_status",
        "supersedes", "derived_from_artifact_id", "source_topic_id", "source_branch_id", "source_item_path",
        "operation", "image_operation", "edit_operation", "edit_mode", "visual_operation", "action",
        "request_anchor", "prompt_summary", "source_asset_id", "source_asset_message_id",
        "generation_model", "quality", "description", "summary", "data_summary",
        "preview", "alt", "caption", "label", "format", "language", "topic_origin_message_id",
    )
    item: dict[str, Any] = {}
    for key in allowed:
        value_part = value.get(key)
        if value_part in (None, "", [], {}):
            continue
        if key in {"url", "path", "ref"}:
            locator = _text(value_part)
            if locator.lower().startswith(("data:", "blob:")) or len(locator) > 480:
                continue
            item[key] = locator[:480]
        elif key == "size_bytes":
            try:
                item[key] = max(0, int(value_part))
            except (TypeError, ValueError):
                continue
        elif key == "sequence_index":
            try:
                item[key] = int(value_part)
            except (TypeError, ValueError):
                continue
        elif key in {"description", "summary", "data_summary", "preview"}:
            # Descriptive metadata only: never persist inline render/data payloads.
            summary = _text(value_part)
            if summary.lower().startswith(("data:", "blob:")):
                continue
            item[key] = summary[:280]
        elif key in {"series_count", "point_count", "row_count", "column_count", "sequence_index", "size_bytes", "revision_number"}:
            try:
                item[key] = max(0, int(value_part))
            except (TypeError, ValueError):
                continue
        else:
            item[key] = _text(value_part)[:180]
    if default_role and not item.get("asset_role"):
        item["asset_role"] = default_role[:40]
    if not any(item.get(key) for key in ("filename", "name", "title", "asset_id", "artifact_id", "id", "ref", "url", "path", "kind", "type", "artifact_type", "output_type")):
        return {}
    return item



def _dialogue_artifact_family(value: Any) -> str:
    low = _text(value).lower().replace("-", "_").replace(" ", "_")
    if not low:
        return ""
    aliases = (
        ("graph", ("graph", "chart", "plot")),
        ("table", ("table", "spreadsheet", "xlsx", "csv")),
        ("formula", ("formula", "equation", "math")),
        ("diagram", ("diagram", "flowchart", "schema", "drawing")),
        ("code", ("code", "script", "source_code")),
        ("link", ("link", "url", "uri", "hyperlink")),
        ("copy", ("copy", "copy_block", "copyable_text", "text_copy_block")),
        ("image", ("image", "photo", "picture", "gallery", "screenshot")),
        ("file", ("file", "document", "pdf", "presentation", "text_file")),
    )
    for family, markers in aliases:
        if any(marker in low for marker in markers):
            return family
    return ""


def _apply_artifact_revision_lineage(
    descriptor: dict[str, Any],
    *,
    transition_analysis: dict[str, Any],
    dialogue_thread: dict[str, Any],
    identity: dict[str, Any],
    current_request: str,
) -> dict[str, Any]:
    """Attach a new output version to the exact prior artifact and dialogue root."""
    item = dict(descriptor)
    if _text(item.get("asset_role")).lower() == "user_input":
        return item
    current_family = _dialogue_artifact_family(" ".join(
        _text(item.get(key)) for key in (
            "artifact_family", "kind", "type", "artifact_type", "output_type",
            "mime_type", "filename", "title",
        ) if _text(item.get(key))
    ))
    # Every output is born inside a stable topic/branch, including a first version.
    # Revisions add a parent/version chain without moving that artifact to a new chat.
    item.update({
        "artifact_family": current_family,
        "topic_id": _text(dialogue_thread.get("topic_id"))[:120],
        "branch_id": _text(dialogue_thread.get("branch_id"))[:120],
        "origin_message_id": _text(
            dialogue_thread.get("origin_message_id") or dialogue_thread.get("topic_origin_message_id")
            or identity.get("message_id")
        )[:120],
        "source_topic_id": _text(dialogue_thread.get("topic_id"))[:120],
        "source_branch_id": _text(dialogue_thread.get("branch_id"))[:120],
        "source_message_id": _text(identity.get("message_id"))[:120],
    })
    if _text(transition_analysis.get("classification")).upper() != "ARTIFACT_REVISION":
        return item
    requested_family = _text((transition_analysis.get("current_request") or {}).get("artifact_family")).lower()
    if not requested_family or current_family != requested_family:
        return item
    targets = transition_analysis.get("revision_targets") if isinstance(transition_analysis.get("revision_targets"), list) else []
    target = next((row for row in targets if isinstance(row, dict) and _text(row.get("family")) == requested_family), {})
    if not target:
        return item
    old_artifact_id = _text(target.get("artifact_id") or target.get("source_message_id"))[:140]
    old_message_id = _text(target.get("source_message_id") or (transition_analysis.get("previous_exchange") or {}).get("message_id"))[:120]
    root_message_id = _text(
        dialogue_thread.get("origin_message_id") or dialogue_thread.get("topic_origin_message_id")
        or target.get("origin_message_id") or old_message_id
    )[:120]
    prior_chain = _text(target.get("revision_chain_id"))
    chain_seed = "|".join((
        _text(dialogue_thread.get("topic_id")), requested_family,
        old_artifact_id or old_message_id, root_message_id,
    ))
    revision_chain_id = prior_chain or ("artifact-chain-" + hashlib.sha256(chain_seed.encode("utf-8")).hexdigest()[:20])
    try:
        revision_number = max(1, int(target.get("revision_number") or 1) + 1)
    except (TypeError, ValueError):
        revision_number = 2
    item.update({
        "topic_id": _text(dialogue_thread.get("topic_id") or target.get("topic_id"))[:120],
        "branch_id": _text(dialogue_thread.get("branch_id") or target.get("branch_id"))[:120],
        "origin_message_id": root_message_id,
        "source_topic_id": _text(target.get("topic_id") or dialogue_thread.get("topic_id"))[:120],
        "source_branch_id": _text(target.get("branch_id") or dialogue_thread.get("branch_id"))[:120],
        "source_message_id": _text(identity.get("message_id"))[:120],
        "parent_message_id": old_message_id,
        "revision_of": old_artifact_id or old_message_id,
        "derived_from_artifact_id": old_artifact_id,
        "supersedes": old_artifact_id or old_message_id,
        "revision_chain_id": revision_chain_id,
        "revision_number": revision_number,
        "revision_status": "revised",
        "operation": _text(current_request)[:180],
    })
    return item


def _build_dialogue_thread_context(
    *,
    user_id: Any,
    user_text: str,
    dialogue_context: dict[str, Any],
    question_sequence: list[dict[str, Any]],
    identity: dict[str, Any],
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact topic→branch index while retaining the existing memory engine."""
    context = dialogue_context if isinstance(dialogue_context, dict) else {}
    branch = context.get("active_branch") if isinstance(context.get("active_branch"), dict) else {}
    anchor = context.get("anchor") if isinstance(context.get("anchor"), dict) else {}
    selected = context.get("selected_pairs") if isinstance(context.get("selected_pairs"), list) else []
    topic_context = context.get("topic_context") if isinstance(context.get("topic_context"), dict) else {}
    relation = _text(context.get("relation") or "NEW").upper()
    latest_assistant_anchor = context.get("latest_assistant_anchor") if isinstance(context.get("latest_assistant_anchor"), dict) else {}
    recent_branch_anchor = context.get("recent_branch_anchor") if isinstance(context.get("recent_branch_anchor"), dict) else {}
    recent_exchange_window = context.get("recent_exchange_window") if isinstance(context.get("recent_exchange_window"), list) else []
    latest_answer_relation = context.get("latest_answer_relation") if isinstance(context.get("latest_answer_relation"), dict) else {}
    current_dialog_continuation = relation == "CONTINUE" and not context.get("contextual_history_match") and bool(latest_assistant_anchor)
    if current_dialog_continuation:
        # A contextual request may resolve to an earlier answer inside the same
        # active 5–10 exchange branch. Keep that matched answer as the operation
        # anchor; the real latest answer remains separately available in the trail.
        selected_anchor = recent_branch_anchor or latest_assistant_anchor
        anchor = {
            **anchor,
            "message_id": _text(selected_anchor.get("message_id") or anchor.get("message_id")),
            "user": _text(selected_anchor.get("user") or selected_anchor.get("user_request") or anchor.get("user")),
            "april": _text(selected_anchor.get("april") or anchor.get("april"))[:480],
            "assistant_last_message": _text(selected_anchor.get("assistant_last_message") or selected_anchor.get("assistant_message") or anchor.get("assistant_last_message"))[:5200],
            "assistant_structured_output": selected_anchor.get("assistant_structured_output") or anchor.get("assistant_structured_output") or [],
            "topic_id": _text(selected_anchor.get("topic_id") or anchor.get("topic_id")),
            "topic_origin_message_id": _text(selected_anchor.get("topic_origin_message_id") or selected_anchor.get("origin_message_id") or anchor.get("topic_origin_message_id")),
        }
    continuing = relation == "CONTINUE" and bool(anchor or selected)
    uid = _text(user_id)
    dialog_id = _text(identity.get("dialog_id") or identity.get("conversation_id"))
    message_id = _text(identity.get("message_id"))
    parent_message_id = _text(
        anchor.get("message_id") or anchor.get("source_message_id") or branch.get("message_id")
    ) if continuing else ""
    root_message_id = _text(
        anchor.get("topic_origin_message_id") or anchor.get("origin_message_id")
        or branch.get("topic_origin_message_id") or branch.get("origin_message_id")
    ) if continuing else message_id
    # When State Manager matched the hot branch, its expanded manifest supplies the
    # durable topic root. Reuse it instead of deriving a fresh topic from this turn.
    manifest_root = _text(topic_context.get("root_message_id"))
    if continuing and manifest_root:
        root_message_id = manifest_root
    if continuing and not root_message_id:
        root_message_id = parent_message_id or message_id

    topic = (
        _text(branch.get("topic") or anchor.get("topic") or anchor.get("branch_summary")
              or context.get("active_topic") or user_text)
        if continuing else _text(user_text)
    )[:240]
    persisted_topic_id = _text(
        anchor.get("topic_id") or anchor.get("selected_topic_id")
        or branch.get("selected_topic_id") or branch.get("topic_id")
    )
    manifest_topic_id = _text(topic_context.get("topic_id"))
    if continuing and manifest_topic_id:
        # The manifest was built from the exact matched anchor's canonical topic;
        # it wins over a missing/derived ID but never over an explicit topic boundary.
        persisted_topic_id = manifest_topic_id
    manifest_topic = _text(topic_context.get("topic"))
    if continuing and manifest_topic:
        topic = manifest_topic[:240]
    topic_seed = "|".join((uid, dialog_id, root_message_id or message_id, topic.casefold()))
    topic_id = persisted_topic_id or (
        "topic-" + hashlib.sha256(topic_seed.encode("utf-8")).hexdigest()[:20]
    )
    persisted_branch_id = _text(branch.get("branch_id") or anchor.get("branch_id"))
    active_work_branch = context.get("active_work_branch") if isinstance(context.get("active_work_branch"), dict) else {}
    branch_seed = "|".join((uid, dialog_id, topic_id, root_message_id or parent_message_id or message_id))
    branch_id = persisted_branch_id or (
        "branch-" + hashlib.sha256(branch_seed.encode("utf-8")).hexdigest()[:20]
    )

    # Reuse the branch's compact durable trail, not just the last isolated pair.
    # This keeps earlier constraints and sequence metadata recoverable when the
    # retrieval window selects only one or two canonical USER↔APRIL pairs.
    steps = []
    seen_step_ids = set()
    for pair in selected[-12:]:
        if not isinstance(pair, dict):
            continue
        for prior_step in pair.get("recent_steps") or []:
            if not isinstance(prior_step, dict):
                continue
            prior_id = _text(prior_step.get("message_id"))
            if prior_id and prior_id not in seen_step_ids:
                steps.append(dict(prior_step))
                seen_step_ids.add(prior_id)
        pair_id = _text(pair.get("message_id") or pair.get("source_message_id"))
        if pair_id and pair_id not in seen_step_ids:
            steps.append({
                "message_id": pair_id[:120],
                "user_request": _text(pair.get("user") or pair.get("user_text"))[:240],
                "answer_summary": _text(pair.get("april") or pair.get("summary") or pair.get("branch_summary"))[:280],
                "topic_id": _text(pair.get("topic_id") or topic_id)[:120],
                "branch_id": _text(pair.get("branch_id") or branch_id)[:120],
            })
            seen_step_ids.add(pair_id)
    steps = steps[-24:]

    # Merge prior question decomposition with this turn's decomposition, preserving
    # stable topic/branch bindings and avoiding duplicates from overlapping pairs.
    question_steps = []
    seen_question_keys = set()
    for pair in selected[-12:]:
        if not isinstance(pair, dict):
            continue
        for prior_question in pair.get("question_sequence") or []:
            if not isinstance(prior_question, dict):
                continue
            prior_item = dict(prior_question)
            prior_request = _text(prior_item.get("request") or prior_item.get("question"))
            prior_key = (
                _text(prior_item.get("message_id") or prior_item.get("request_key")),
                prior_request.casefold(),
                _text(prior_item.get("topic_id") or prior_item.get("topic")).casefold(),
            )
            if prior_key not in seen_question_keys:
                question_steps.append(prior_item)
                seen_question_keys.add(prior_key)
    for item in (question_sequence or [])[:8]:
        if not isinstance(item, dict):
            continue
        dialogue_search = item.get("dialogue_search") if isinstance(item.get("dialogue_search"), dict) else {}
        outputs = item.get("output_types") if isinstance(item.get("output_types"), list) else []
        current_step = {
            "message_id": message_id[:120],
            "request_key": _text(item.get("request_key"))[:120],
            "step_index": item.get("step_index"),
            "request": _text(item.get("request") or item.get("question") or item.get("text"))[:220],
            "intent": _text(item.get("semantic_intent") or item.get("intent"))[:80],
            "relation": _text(dialogue_search.get("relation") or item.get("relation") or relation or "NEW").upper()[:32],
            "topic": _text(dialogue_search.get("topic") or item.get("topic") or topic)[:140],
            "topic_id": topic_id[:120],
            "branch_id": branch_id[:120],
            "output_types": [_text(x)[:40] for x in outputs[:8] if _text(x)],
        }
        current_request = _text(current_step.get("request"))
        current_key = (
            _text(current_step.get("message_id") or current_step.get("request_key")),
            current_request.casefold(),
            _text(current_step.get("topic_id") or current_step.get("topic")).casefold(),
        )
        if current_key not in seen_question_keys:
            question_steps.append(current_step)
            seen_question_keys.add(current_key)
    question_steps = question_steps[-32:]

    artifact_index = []
    for pair in selected[-12:]:
        if not isinstance(pair, dict):
            continue
        artifacts = []
        for artifact_field in ("artifact_index", "assistant_artifact_index"):
            field_items = pair.get(artifact_field) if isinstance(pair.get(artifact_field), list) else []
            artifacts.extend(field_items[:80])
        protected = pair.get("protected_structured_data") if isinstance(pair.get("protected_structured_data"), dict) else {}
        protected_items = protected.get("items") if isinstance(protected.get("items"), list) else []
        for protected_item in protected_items[:80]:
            if not isinstance(protected_item, dict):
                continue
            protected_data = protected_item.get("data") if isinstance(protected_item.get("data"), dict) else {}
            raw_source_path = protected_item.get("index")
            if isinstance(raw_source_path, (list, tuple)):
                source_item_path = ".".join(str(part) for part in raw_source_path[:8])
            else:
                source_item_path = _text(raw_source_path)[:120]
            artifact_descriptor = {
                "kind": _text(protected_item.get("kind")),
                "title": _text(protected_data.get("title") or protected_data.get("label") or protected_data.get("filename")),
                "summary": _text(protected_data.get("description") or protected_data.get("context") or protected_data.get("summary"))[:260],
                "url": _text(protected_data.get("url") or protected_data.get("href") or protected_data.get("uri")),
                "filename": _text(protected_data.get("filename")),
                "language": _text(protected_data.get("language")),
                "source_message_id": _text(pair.get("message_id") or pair.get("source_message_id")),
                "source_item_path": source_item_path,
                "topic_id": _text(pair.get("topic_id")),
                "branch_id": _text(pair.get("branch_id")),
            }
            # The protected block may wrap its canonical payload one level deeper.
            # Copy only compact identifiers, lineage and operation metadata into
            # the topic index; never copy table rows, chart points, code or base64.
            protected_metadata_keys = (
                "artifact_id", "asset_id", "id", "ref", "url", "href", "uri", "path",
                "filename", "name", "title", "label", "kind", "type", "renderer", "viewer",
                "mime_type", "content_type", "media_type", "format", "artifact_type",
                "output_type", "artifact_family", "asset_role", "source_type", "language",
                "revision_of", "revision_chain_id", "revision_number", "revision_status",
                "supersedes", "derived_from_artifact_id", "source_topic_id", "source_branch_id",
                "source_message_id", "asset_message_id", "origin_message_id", "parent_message_id",
                "topic_origin_message_id", "operation", "image_operation", "edit_operation",
                "edit_mode", "visual_operation", "action", "request_anchor", "prompt_summary",
                "source_asset_id", "source_asset_message_id", "generation_model", "quality",
                "chart_type", "graph_type", "copy_action", "row_count", "column_count",
                "series_count", "point_count", "size_bytes", "checksum", "alt", "caption",
                "preview", "description", "summary", "data_summary",
            )
            metadata_sources = [protected_data]
            for nested_key in ("payload", "metadata", "artifact", "asset"):
                nested = protected_data.get(nested_key)
                if isinstance(nested, dict):
                    metadata_sources.append(nested)
            for metadata_source in metadata_sources:
                for metadata_key in protected_metadata_keys:
                    metadata_value = metadata_source.get(metadata_key)
                    if metadata_value in (None, "", [], {}):
                        continue
                    if metadata_key in {"url", "href", "uri", "path", "ref"}:
                        locator = _text(metadata_value)
                        if locator.lower().startswith(("data:", "blob:")) or len(locator) > 480:
                            continue
                        artifact_descriptor[metadata_key] = locator[:480]
                    elif metadata_key in {"revision_number", "row_count", "column_count", "series_count", "point_count", "size_bytes"}:
                        try:
                            artifact_descriptor[metadata_key] = max(0, int(metadata_value))
                        except (TypeError, ValueError):
                            continue
                    elif metadata_key in {"description", "summary", "data_summary", "preview", "caption", "alt", "prompt_summary"}:
                        compact_value = _text(metadata_value)
                        if compact_value.lower().startswith(("data:", "blob:")):
                            continue
                        artifact_descriptor[metadata_key] = compact_value[:280]
                    else:
                        artifact_descriptor[metadata_key] = _text(metadata_value)[:180]
            artifacts.append(artifact_descriptor)
        for artifact in artifacts[:160]:
            default_role = "april_output" if artifact in (pair.get("assistant_artifact_index") or []) else ""
            descriptor = _dialogue_thread_asset_descriptor(artifact, default_role)
            if descriptor:
                descriptor.setdefault("source_message_id", _text(pair.get("message_id") or pair.get("source_message_id"))[:120])
                descriptor.setdefault("topic_id", _text(pair.get("topic_id"))[:120])
                descriptor.setdefault("branch_id", _text(pair.get("branch_id"))[:120])
                artifact_index.append(descriptor)
    for attachment in (attachments or [])[:12]:
        descriptor = _dialogue_thread_asset_descriptor(attachment, "user_input")
        if descriptor:
            artifact_index.append(descriptor)
    # Keep this index purely descriptive; never copy render payloads or base64 into it.
    deduped_artifacts = []
    seen_artifacts = set()
    for item in artifact_index:
        artifact_identity = _text(
            item.get("asset_id") or item.get("artifact_id") or item.get("id")
            or item.get("ref") or item.get("url") or item.get("path")
            or item.get("filename") or item.get("name") or item.get("title")
        )
        source_identity = _text(item.get("source_message_id") or item.get("asset_message_id"))
        key = (
            artifact_identity or source_identity,
            source_identity,
            _text(item.get("source_item_path")),
            _text(item.get("artifact_family") or item.get("kind") or item.get("type") or item.get("artifact_type")),
            _text(item.get("revision_chain_id") or item.get("revision_number")),
        )
        if key != ("", "", "", "", "") and key not in seen_artifacts:
            seen_artifacts.add(key)
            deduped_artifacts.append(item)
    return {
        "schema": "april_dialogue_thread_v1",
        "topic_id": topic_id[:120],
        "branch_id": branch_id[:120],
        "topic": topic,
        "branch_summary": _text(branch.get("branch_summary") or anchor.get("branch_summary") or topic)[:640],
        "relation": relation,
        "recent_exchange_window": [dict(item) for item in recent_exchange_window[-10:] if isinstance(item, dict)],
        "matched_recent_branch_anchor": {
            "message_id": _text(recent_branch_anchor.get("message_id"))[:120],
            "topic_id": _text(recent_branch_anchor.get("topic_id"))[:120],
            "branch_id": _text(recent_branch_anchor.get("branch_id"))[:120],
            "same_dialog": bool(recent_branch_anchor.get("same_dialog", True)),
        } if recent_branch_anchor else {},
        "last_turn_link": {
            "decision": (
                "CURRENT_BRANCH_CONTINUATION" if current_dialog_continuation
                else "HISTORICAL_BRANCH_REACTIVATION" if context.get("contextual_history_match") and relation == "CONTINUE"
                else "NEW_TOPIC" if relation != "CONTINUE"
                else "CONTEXT_CONTINUATION"
            ),
            "current_request": _text(user_text)[:320],
            "anchor_message_id": _text(latest_answer_relation.get("message_id") or latest_assistant_anchor.get("message_id"))[:120],
            "anchor_topic_id": _text(latest_answer_relation.get("topic_id") or topic_id)[:120],
            "anchor_branch_id": _text(latest_answer_relation.get("branch_id") or branch_id)[:120],
            "latest_answer_match": bool(latest_answer_relation.get("matched")) if current_dialog_continuation else False,
            "answer_subject_overlap": float(latest_answer_relation.get("answer_subject_overlap") or 0.0),
            "previous_answer_expects_user_input": bool(latest_answer_relation.get("expects_user_input")),
        },
        "topic_origin_message_id": root_message_id[:120],
        "origin_message_id": root_message_id[:120],
        "parent_message_id": parent_message_id[:120],
        "last_message_id": message_id[:120],
        "dialog_id": dialog_id[:120],
        "active_topic_id": _text(branch.get("active_topic_id") or topic_id)[:120],
        "selected_topic_id": _text(branch.get("selected_topic_id") or topic_id)[:120],
        "work_id": _text(active_work_branch.get("work_id"))[:120],
        "last_action": _text(context.get("user_operation", {}).get("type") if isinstance(context.get("user_operation"), dict) else "")[:100],
        "request_summary": _text(user_text)[:320],
        "recent_steps": steps[-24:],
        "question_sequence": question_steps,
        "artifact_index": deduped_artifacts[-80:],
        "topic_context_manifest": ({
            "schema": _text(topic_context.get("schema") or "april_active_topic_context_v1")[:60],
            "topic_id": _text(topic_context.get("topic_id") or topic_id)[:120],
            "topic": _text(topic_context.get("topic") or topic)[:180],
            "root_message_id": _text(topic_context.get("root_message_id") or root_message_id)[:120],
            "pair_count": max(0, int(topic_context.get("pair_count") or len(selected))),
            "branch_count": max(0, int(topic_context.get("branch_count") or 0)),
            "summary": _text(topic_context.get("summary"))[:1800],
            # Keep each known branch identity and its latest compact description, not
            # the branch's binary assets or the full duplicate transcript.
            "branches": [
                {
                    "branch_id": _text(item.get("branch_id"))[:120],
                    "topic": _text(item.get("topic"))[:120],
                    "root_message_id": _text(item.get("root_message_id"))[:120],
                    "summary": _text(item.get("summary"))[:260],
                    "pair_count": max(0, int(item.get("pair_count") or 0)),
                    "last_message_id": _text(item.get("last_message_id"))[:120],
                }
                for item in (topic_context.get("branches") or [])[:80]
                if isinstance(item, dict)
            ],
            "artifact_count": max(0, int(topic_context.get("artifact_count") or 0)),
            "artifact_index": [
                _dialogue_thread_asset_descriptor(item, "april_output")
                for item in (topic_context.get("artifact_index") or [])[:80]
                if isinstance(item, dict)
            ],
            "source_message_ids": [_text(value)[:120] for value in (topic_context.get("source_message_ids") or [])[:160] if _text(value)],
        } if continuing and topic_context else {}),
    }


def _stable_scene_id(identity: dict[str, str]) -> str:
    """Return one deterministic scene ID for the progressive and final turn payloads.

    The Web receives the text-ready scene before a slow image render and the final
    SceneContract afterwards. Those are two states of one assistant turn, not two
    messages, so both payloads must share the same scene identity.
    """
    parts = (
        _text(identity.get("user_id")),
        _text(identity.get("conversation_id") or identity.get("dialog_id")),
        _text(identity.get("message_id")),
        _text(identity.get("flow_id")),
    )
    source = "|".join(parts).strip("|") or "missing-turn-identity"
    return "scene_" + hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]




def _is_verified_web_image_gallery_block(block: Any) -> bool:
    """Allow only the server-created C_WEB_ROOM gallery made from verified image_result URLs."""
    if not isinstance(block, dict):
        return False
    if str(block.get("type") or block.get("artifact_type") or "").strip().lower() not in {"gallery", "image_gallery"}:
        return False
    if block.get("verified_web_search_gallery") is not True:
        return False
    if str(block.get("source_room") or "").strip().upper() != "C_WEB_ROOM":
        return False
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
    if payload.get("kind") != "web_image_search_results" or payload.get("source_kind") != "openai_web_search":
        return False
    images = payload.get("images")
    if not isinstance(images, list) or not images or len(images) > 8:
        return False
    try:
        from blocks.C_WEB_ROOM import normalize_image_results
        normalized = normalize_image_results(images, limit=8)
    except Exception:
        return False
    # Every displayed image must have a validated public image URL and its
    # originating source page. Do not silently keep a partially invalid gallery.
    return len(normalized) == len(images)


def _has_concrete_image_source(block: Any) -> bool:
    """Accept actual image/cache/vector sources; reject prompt-only image placeholders."""
    if not isinstance(block, dict):
        return False
    source_prefixes = (
        "data:image/", "blob:", "https://", "http://", "/api/v1/images/",
        "/api/images/", "/images/", "/uploads/", "april-cache://",
        "april_cached_visual://", "feather-asset://",
    )
    def visit(value: Any, key_hint: str = "", depth: int = 0) -> bool:
        if depth > 7 or value is None:
            return False
        if isinstance(value, str):
            candidate = value.strip()
            low = candidate[:512].lower()
            if low.startswith(source_prefixes):
                return True
            if re.search(r"<svg(?:\s|>)", candidate[:1024], re.IGNORECASE):
                return True
            if re.search(r"(?:^|\s)[^\s<>\"']+\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]\S*)?$", candidate, re.IGNORECASE):
                return True
            if key_hint in {"base64", "image_base64", "imagebase64", "data"} and len(candidate) >= 256:
                return bool(re.fullmatch(r"[A-Za-z0-9+/=\s]+", candidate))
            return False
        if isinstance(value, (list, tuple)):
            return any(visit(item, key_hint, depth + 1) for item in value)
        if not isinstance(value, dict):
            return False
        media_keys = {
            "src", "url", "image_url", "imageurl", "asset_url", "asseturl", "uri",
            "data_uri", "datauri", "image_data_uri", "imagedatauri", "image_base64",
            "imagebase64", "base64", "svg", "svg_content", "svgcontent", "image",
            "images", "gallery", "items", "sources", "source", "media", "visual",
            "visuals", "payload", "data", "artifact", "artifacts", "content", "metadata",
            "asset_name", "image_asset_name", "asset_path", "image_asset_path",
        }
        for key, child in value.items():
            normalized = str(key).replace("-", "_").lower()
            if normalized not in media_keys:
                continue
            if normalized in {"asset_name", "image_asset_name", "asset_path", "image_asset_path"}:
                name = str(child or "").strip()
                if name and re.search(r"\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#].*)?$", name, re.IGNORECASE):
                    return True
                continue
            if visit(child, normalized, depth + 1):
                return True
        return False
    return visit(block)

def _is_structured_3d_graph_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    block_type = _text(block.get("type") or block.get("artifact_type")).lower()
    if block_type not in {"graph", "chart", "plot"}:
        return False
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
    if not payload and isinstance(block.get("artifact"), dict):
        candidate = block["artifact"].get("payload")
        payload = candidate if isinstance(candidate, dict) else {}
    representation = _text(payload.get("representation") or payload.get("graph_type") or payload.get("chart_type")).lower()
    return bool(
        "3d" in representation
        or payload.get("three_d") is True
        or payload.get("dimensions") == 3
        or payload.get("objects_3d")
        or payload.get("spheres")
        or payload.get("surface_grid")
        or payload.get("z_values")
        or any(
            isinstance(point, dict) and ("z" in point or "value_z" in point)
            for series in (payload.get("series") or []) if isinstance(series, dict)
            for point in (series.get("points") or series.get("data") or [])
        )
    )


def _compact_question_search(
    context: dict[str, Any],
    query: str = "",
    semantics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bounded per-question retrieval context for the existing Provider sequence."""
    if not isinstance(context, dict):
        return {"status": "unavailable", "relation": "NEW", "context": []}

    def compact_pair(item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            return {}
        # Keep per-question retrieval semantic and bounded. Carry the selected
        # source's lossless structure as an internal hand-off to Provider's
        # _select_protected_structured_data(). Provider extracts it into the single
        # top-level PROTECTED_STRUCTURED_DATA lane before prompt compaction; the
        # REQUEST_SEQUENCE serializer later removes this sidecar, so it is not
        # duplicated into every model-facing subtask.
        sections = []
        for section in (item.get("sections") or [])[:4]:
            if not isinstance(section, dict):
                continue
            sections.append({
                "heading": _text(section.get("heading"))[:160],
                "summary": _text(section.get("summary"))[:300],
                "order": section.get("order"),
                "message_id": _text(section.get("message_id"))[:120],
                "source_message_id": _text(section.get("source_message_id") or section.get("message_id"))[:120],
                "topic_id": _text(section.get("topic_id") or item.get("topic_id"))[:100],
                "topic_origin_message_id": _text(section.get("topic_origin_message_id") or item.get("origin_message_id"))[:120],
            })
        compact = {
            "topic": _text(item.get("topic"))[:200],
            "user": _text(item.get("user"))[:360],
            "april": _text(item.get("april"))[:480],
            # Keep April's exact last answer and non-binary structured output as
            # first-class continuation evidence. The compact outline remains for
            # token-efficient history summaries; it no longer replaces the answer.
            "assistant_last_message": _text(item.get("assistant_last_message"))[:5200],
            "assistant_structured_output": item.get("assistant_structured_output") if isinstance(item.get("assistant_structured_output"), list) else [],
            "assistant_artifact_index": item.get("assistant_artifact_index") if isinstance(item.get("assistant_artifact_index"), list) else [],
            "sections": sections,
            "message_id": _text(item.get("message_id"))[:120],
            "topic_id": _text(item.get("topic_id"))[:100],
            "origin_message_id": _text(item.get("origin_message_id") or item.get("topic_origin_message_id"))[:120],
            "origin_turn": item.get("origin_turn"),
            "first_at": item.get("first_at") or item.get("topic_origin_at"),
            "last_at": item.get("last_at") or item.get("topic_last_at"),
            "same_dialog": bool(item.get("same_dialog")),
        }
        # Optional exact source text is forwarded only when State Manager has
        # selected a verified matching DB pair. It is never reconstructed from a summary.
        if item.get("preserve_source_text") is True:
            compact.update({
                "preserve_source_text": True,
                "source_user_text": _text(item.get("source_user_text"))[:1800],
                "source_april_text": _text(item.get("source_april_text"))[:5200],
                "source_user_text_chars": item.get("source_user_text_chars"),
                "source_april_text_chars": item.get("source_april_text_chars"),
                "source_user_text_complete": bool(item.get("source_user_text_complete")),
                "source_april_text_complete": bool(item.get("source_april_text_complete")),
                "source_content_complete": bool(item.get("source_content_complete")),
                "source_text_origin": _text(item.get("source_text_origin") or "dialogue_memory")[:40],
            })
        # Do not reconstruct structured data from clipped text. Preserve the exact
        # source payload (including its source_message_id/checksum) only when it is
        # a real, value-bearing structure; Provider will validate/route it by source.
        protected = item.get("protected_structured_data")
        if (
            isinstance(protected, dict)
            and isinstance(protected.get("items"), list)
            and protected.get("items")
            and _text(protected.get("source_answer"))
        ):
            compact["protected_structured_data"] = protected
        return compact

    anchor = context.get("anchor") if isinstance(context.get("anchor"), dict) else {}
    section = context.get("selected_section") if isinstance(context.get("selected_section"), dict) else {}
    # Preserve the five evidence pairs selected by Premium history search. The
    # previous two-pair cap discarded valid temporal/topic matches before the model.
    pairs = [compact_pair(item) for item in (context.get("selected_pairs") or [])[:12]]
    pairs = [item for item in pairs if item]
    latest_assistant_anchor = context.get("latest_assistant_anchor") if isinstance(context.get("latest_assistant_anchor"), dict) else {}
    # For a continuation of the current chat, the last assistant message is the
    # first evidence pair. Only after it fails semantic matching does the State
    # Manager select an older 24h topic (contextual_history_match=True).
    if _text(context.get("relation")).upper() == "CONTINUE" and not context.get("contextual_history_match") and latest_assistant_anchor:
        latest_id = _text(latest_assistant_anchor.get("message_id"))
        latest_pair = next((pair for pair in pairs if latest_id and _text(pair.get("message_id")) == latest_id), None)
        if latest_pair is None:
            latest_pair = compact_pair(latest_assistant_anchor)
            if latest_pair:
                latest_pair["user"] = _text(latest_assistant_anchor.get("user") or latest_assistant_anchor.get("user_request"))[:1800]
                latest_pair["assistant_last_message"] = _text(
                    latest_assistant_anchor.get("assistant_last_message")
                    or latest_assistant_anchor.get("assistant_message")
                )[:5200]
                latest_pair["assistant_structured_output"] = latest_assistant_anchor.get("assistant_structured_output") or []
        elif latest_pair:
            latest_pair["assistant_last_message"] = _text(
                latest_assistant_anchor.get("assistant_last_message")
                or latest_assistant_anchor.get("assistant_message")
                or latest_pair.get("assistant_last_message")
            )[:5200]
        if latest_pair:
            pairs = [latest_pair] + [pair for pair in pairs if _text(pair.get("message_id")) != _text(latest_pair.get("message_id"))]
    pending = context.get("pending_clarification") if isinstance(context.get("pending_clarification"), dict) else {}
    options = []
    for item in (pending.get("options") or [])[:3]:
        if not isinstance(item, dict):
            continue
        options.append({
            "topic": _text(item.get("topic"))[:180],
            "heading": _text(item.get("heading"))[:180],
            "summary": _text(item.get("summary"))[:280],
            "message_id": _text(item.get("message_id"))[:120],
        })
    semantics = dict(semantics or {})
    repair_features = semantics.get("pragmatic_features") if isinstance(semantics.get("pragmatic_features"), dict) else {}
    state_search = context.get("search") if isinstance(context.get("search"), dict) else {}
    active_repair = bool(
        semantics.get("active_branch_repair")
        or repair_features.get("active_branch_repair")
        or context.get("active_branch_repair")
        or state_search.get("active_branch_repair")
    )
    anchor_message_id = _text(anchor.get("message_id"))
    if active_repair and anchor_message_id:
        # Provider compaction has stricter pair limits than State Manager. Put the
        # exact challenged USER↔APRIL source first so the wrong answer is not lost
        # when the prompt is reduced to one evidence pair.
        anchor_pair_index = next((i for i, pair in enumerate(pairs)
                                  if _text(pair.get("message_id")) == anchor_message_id), -1)
        if anchor_pair_index > 0:
            pairs = [pairs[anchor_pair_index]] + pairs[:anchor_pair_index] + pairs[anchor_pair_index + 1:]
    history_request = bool(context.get("history_request") or semantics.get("history_request"))
    topic_index = []
    requested_topic_count = max(1, min(10, int(
        semantics.get("requested_topic_count") or context.get("requested_topic_count") or 10
    )))
    minimum_topic_count = max(1, min(requested_topic_count, int(
        semantics.get("minimum_topic_count") or context.get("minimum_topic_count") or min(5, requested_topic_count)
    )))
    if history_request:
        topic_index = [
            {
                "number": item.get("number"),
                "topic": _text(item.get("topic"))[:200],
                "summary": _text(item.get("summary"))[:320],
                "last_question": _text(item.get("last_question"))[:200],
                "message_id": _text(item.get("message_id"))[:120],
                "topic_id": _text(item.get("topic_id"))[:100],
                "origin_message_id": _text(item.get("origin_message_id"))[:120],
                "origin_turn": item.get("origin_turn"),
                "first_at": item.get("first_at"),
                "last_at": item.get("last_at"),
                "pair_count": item.get("pair_count") or item.get("turns"),
                "branch_ids": list(item.get("branch_ids") or [])[:8],
                "active_branch_id": _text(item.get("active_branch_id"))[:120],
                "sections": [
                    {
                        "heading": _text(sec.get("heading"))[:100],
                        "summary": _text(sec.get("summary"))[:160],
                        "order": sec.get("order"),
                        "message_id": _text(sec.get("message_id"))[:120],
                        "source_message_id": _text(sec.get("source_message_id") or sec.get("message_id"))[:120],
                        "topic_id": _text(sec.get("topic_id") or item.get("topic_id"))[:100],
                        "topic_origin_message_id": _text(sec.get("topic_origin_message_id") or item.get("origin_message_id"))[:120],
                    }
                    for sec in (item.get("sections") or [])[:4] if isinstance(sec, dict)
                ],
            }
            for item in (context.get("topic_index") or [])[:requested_topic_count] if isinstance(item, dict)
        ]
    history_topics = [
        {
            "number": item.get("number"),
            "topic": _text(item.get("topic"))[:200],
            "summary": _text(item.get("summary"))[:320],
            "last_question": _text(item.get("last_question"))[:200],
            "message_id": _text(item.get("message_id"))[:120],
            "topic_id": _text(item.get("topic_id"))[:100],
            "origin_message_id": _text(item.get("origin_message_id"))[:120],
            "origin_turn": item.get("origin_turn"),
            "first_at": item.get("first_at"),
            "last_at": item.get("last_at"),
            "pair_count": item.get("pair_count") or item.get("turns"),
            "branch_ids": list(item.get("branch_ids") or [])[:8],
            "active_branch_id": _text(item.get("active_branch_id"))[:120],
        }
        for item in (context.get("history_topics") or [])[:requested_topic_count] if isinstance(item, dict)
    ] if history_request else []
    return {
        "status": "ready",
        "relation": _text(context.get("relation") or "NEW").upper(),
        "history_request": history_request,
        "requested_topic_count": requested_topic_count if history_request else 0,
        "minimum_topic_count": minimum_topic_count if history_request else 0,
        "time_window": context.get("time_window") if isinstance(context.get("time_window"), dict) else {},
        "time_filter": context.get("time_filter") if isinstance(context.get("time_filter"), dict) else {},
        "semantic_intent": _text(semantics.get("primary_intent") or ("HISTORY_RECALL" if history_request else "NEW_INFORMATION")),
        "retrieval_profile": dict(context.get("retrieval_profile") or semantics.get("retrieval_profile") or {}),
        "active_topic_seed": _text((context.get("retrieval_profile") or {}).get("active_topic_seed") or context.get("active_topic"))[:240],
        "search_method": _text((context.get("retrieval_profile") or {}).get("search_method"))[:80],
        "search_direction": _text(semantics.get("direction") or ("SEARCH_DIALOGUE_HISTORY" if history_request else "ANSWER_NEW_REQUEST")),
        "time_scope": _text(semantics.get("time_scope") or "UNSPECIFIED"),
        "speech_act": _text(semantics.get("speech_act") or "STATEMENT_OR_REQUEST"),
        "communicative_act": _text(semantics.get("communicative_act") or "NEW_OR_STANDALONE"),
        "active_branch_repair": bool(active_repair),
        "active_branch": dict(context.get("active_branch") or state_search.get("active_branch") or {}),
        "active_work_branch": dict(context.get("active_work_branch") or state_search.get("active_work_branch") or {}),
        "hot_work_followup": bool(context.get("hot_work_followup") or state_search.get("hot_work_followup")),
        "hot_work_match_reason": _text(context.get("hot_work_match_reason") or state_search.get("hot_work_match_reason"))[:80],
        "user_operation": dict(context.get("user_operation") or state_search.get("user_operation") or {}),
        "source_retrieval": dict(context.get("source_retrieval") or state_search.get("source_retrieval") or {}),
        "previous_answer_reference": bool(
            semantics.get("previous_answer_reference")
            or (semantics.get("pragmatic_features") or {}).get("previous_answer_reference")
            or context.get("previous_answer_reference")
            or state_search.get("previous_answer_reference")
        ),
        "factual_verification_request": bool(
            semantics.get("factual_verification_request")
            or (semantics.get("pragmatic_features") or {}).get("factual_verification_request")
            or context.get("factual_verification_request")
            or state_search.get("factual_verification_request")
        ),
        "explicit_topic_switch": bool(
            semantics.get("explicit_topic_switch")
            or context.get("explicit_topic_switch")
            or state_search.get("explicit_topic_switch")
        ),
        "tone": _text(semantics.get("tone") or "NEUTRAL"),
        "recommended_response_action": _text(semantics.get("recommended_response_action") or "ANSWER_NORMALLY"),
        "pragmatic_features": dict(semantics.get("pragmatic_features") or {}),
        "history_topics": history_topics,
        "topic_index": topic_index,
        "confidence": round(float(context.get("relation_confidence") or 0.0), 4),
        "reason": _text(context.get("reason"))[:160],
        "topic": (_text(context.get("active_topic")) or _text(query))[:240],
        "anchor": {
            "topic": _text(anchor.get("topic"))[:200],
            "user": _text(anchor.get("user"))[:360],
            "april": _text(anchor.get("april"))[:480],
            "assistant_last_message": _text(anchor.get("assistant_last_message"))[:5200],
            "assistant_structured_output": anchor.get("assistant_structured_output") if isinstance(anchor.get("assistant_structured_output"), list) else [],
            "message_id": _text(anchor.get("message_id"))[:120],
        } if anchor else {},
        "latest_assistant_anchor": dict(context.get("latest_assistant_anchor") or {}),
        "selected_section": {
            "topic": _text(section.get("topic"))[:200],
            "heading": _text(section.get("heading"))[:180],
            "summary": _text(section.get("summary"))[:360],
            "order": section.get("order"),
            "message_id": _text(section.get("message_id"))[:120],
            "source_message_id": _text(section.get("source_message_id") or section.get("message_id"))[:120],
            "topic_id": _text(section.get("topic_id"))[:100],
            "topic_origin_message_id": _text(section.get("topic_origin_message_id"))[:120],
        } if section else {},
        "selected_pairs": pairs,
        "clarification_needed": bool(context.get("clarification_needed")),
        "clarification_prompt": _text(context.get("clarification_prompt"))[:560],
        "clarification_options": options,
    }


def _identity_tuple(identity: dict[str, Any]) -> dict[str, str]:
    return {
        "user_id": _text(identity.get("user_id")),
        "conversation_id": _text(identity.get("conversation_id")),
        "dialog_id": _text(identity.get("dialog_id")),
        "message_id": _text(identity.get("message_id")),
        "flow_id": _text(identity.get("flow_id")),
        "interpretation_id": _text(identity.get("interpretation_id")),
    }


def _select_rooms(interpretation: dict[str, Any]) -> list[dict[str, Any]]:
    """Select registered rooms/engines only from C_ARTIFACT_CONTRACT."""
    intent = interpretation.get("intent") or {}
    input_data = interpretation.get("input") or {}
    selected: list[dict[str, Any]] = []

    required_capabilities: list[str] = []
    if intent.get("wants_image"):
        required_capabilities.extend(["image_generation", "png", "gallery"])
    if intent.get("wants_links"):
        required_capabilities.extend(["link", "url", "preview", "web"])
    if intent.get("wants_code"):
        required_capabilities.extend(["software", "code", "analysis"])
    if intent.get("wants_formula"):
        required_capabilities.extend(["formula", "latex", "math"])
    if intent.get("wants_diagram"):
        required_capabilities.extend(["diagram", "geometry"])
    if intent.get("wants_table"):
        required_capabilities.extend(["table", "structured_data", "tabular"])
    if intent.get("wants_graph"):
        required_capabilities.extend(["graph", "series", "data_visualization"])
    if intent.get("wants_video"):
        required_capabilities.extend(["video", "video_analysis", "video_generation", "video_editing", "video_render", "timeline_editing"])

    # Domain hints from the current request are additive, never authoritative over
    # the Interpretation decision.
    required_capabilities.extend(
        str(x) for x in interpretation.get("routing_capabilities", []) if str(x)
    )

    seen: set[str] = set()
    for room in list_registered_rooms():
        if not room.enabled or room.room_id in seen:
            continue
        caps = set(room.capabilities)
        if caps.intersection(required_capabilities):
            selected.append(
                {
                    "room": room.room_id,
                    "module": room.module,
                    "capabilities": list(room.capabilities),
                    "artifact_type": room.artifact_type,
                    "room_type": room.room_type,
                    "is_engine": room.is_engine,
                }
            )
            seen.add(room.room_id)

    # Text is always a legal primary output. C-ARTIFACT remains the renderer
    # authority even when no specialized room was selected.
    if not selected:
        selected = [
            {
                "room": room.room_id,
                "module": room.module,
                "capabilities": list(room.capabilities),
                "artifact_type": room.artifact_type,
                "room_type": room.room_type,
                "is_engine": room.is_engine,
            }
            for room in list_registered_rooms(include_engines=False)
            if room.room_id in {"it", "WEB_ROOM"}
        ][:1]

    # A C_VIDEO action is the single room authority for all Premium video work.
    if intent.get("wants_video"):
        preferred_video = [item for item in selected if item.get("room") == "C_VIDEO"]
        selected = preferred_video + [item for item in selected if item not in preferred_video]

    # For image generation, keep the generator first and gallery renderer second.
    if intent.get("wants_image"):
        ordered: list[dict[str, Any]] = []
        for preferred in ("APRIL_IMAGES_GENERATION", "GALLERY_ROOM"):
            for item in selected:
                if item["room"] == preferred and item not in ordered:
                    ordered.append(item)
        selected = ordered + [
            item for item in selected if item not in ordered
        ]

    return selected


def _renderer_plan(
    interpretation: dict[str, Any],
    selected_rooms: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Ask C-ARTIFACT for concrete Web renderers; no local renderer map."""
    outputs = list((interpretation.get("intent") or {}).get("requested_outputs") or ["text"])
    plan: list[dict[str, Any]] = []
    seen: set[str] = set()

    for output in outputs:
        key = str(output or "text").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        reg = get_web_renderer_registration(key)
        plan.append(
            {
                "output": key,
                "renderer": reg.get("renderer", ""),
                "viewer": reg.get("viewer", ""),
                "payload_keys": list(reg.get("payload_keys") or []),
                "presentation_engine": "McDowell",
                "source_rooms": [
                    item["room"]
                    for item in selected_rooms
                    if item.get("artifact_type") in {key, "gallery" if key == "image" else key}
                    or key in set(item.get("capabilities") or [])
                ],
            }
        )
    return plan


def _final_portrait_prompt(request_text: str) -> str:
    """Build a clean standalone portrait brief for an explicitly requested person image."""
    source = _text(request_text)
    low = source.lower().replace("ё", "е")
    # This helper is only for an actual portrait/appearance request. A generic
    # phrase such as "покажи его картинку" must not become a human portrait.
    portrait_noun = r"(?:портрет\w*|portrait\w*)"
    action = r"(?:покаж\w*|изобраз\w*|представ\w*|нарис\w*|созда\w*|сгенерир\w*|show|display|present|draw|create|generate)"
    direct_image = bool(
        re.search(rf"{action}\s+(?:мне\s+)?(?:его\s+|ее\s+|её\s+|их\s+)?{portrait_noun}", low, re.I)
        or re.search(rf"(?:его|ее|её|их|his|her|their)\s+{portrait_noun}", low, re.I)
        or re.search(r"(?:как\s+(?:он|она|они)\s+выгляд\w*|внешност\w*|appearance|look\s+like|portrait\s+of)", low, re.I)
    )
    final_image_cue = bool(re.search(
        rf"(?:в\s+(?:самом\s+)?конце|напоследок|в\s+завершени\w*|at\s+the\s+end|finally)[\s\S]{{0,140}}?{action}[\s\S]{{0,90}}?{portrait_noun}",
        low, re.I,
    ))
    if not (direct_image or final_image_cue):
        return ""

    subject_match = re.search(
        r"(?<![\w\u0080-\uffff])(?:про|об|о|about)(?![\w\u0080-\uffff])\s+"
        r"([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё0-9'’-]*)(?=[\s,.;:!?]|$)",
        source, re.I,
    ) or re.search(
        r"(?:портрет\w*|portrait)\s+(?:человека\s+)?([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё'’-]*)",
        source, re.I,
    )
    subject = _text(subject_match.group(1) if subject_match else "").strip(" .,!?:;")
    if re.fullmatch(r"менделеев[а-яё]*", subject.lower()):
        subject = "Dmitri Mendeleev (Дмитрий Иванович Менделеев)"
    if not subject:
        return ""
    return (
        f"Create one standalone, historically grounded portrait of {subject}. "
        "This is one separate visual deliverable; do not combine it with any requested table, "
        "diagram, chart, formula sheet, or document. Show only the person, with historically "
        "plausible clothing and appearance, natural proportions, coherent lighting, and a "
        "neutral background. Do not add labels, captions, borders, or text."
    )


def _apply_presentation_sequence(
    render_blocks: Any,
    answer: str,
    presentation_sequence: Any,
) -> list[dict[str, Any]]:
    """Assign renderer steps and keep each narrative section in a compact block.

    Providers usually return one complete text block. Splitting it at every Markdown
    heading made the Web render dozens of separate blocks; more importantly, cloned
    blocks inherited the original full text from ``payload.content`` and could repeat
    the answer while an image was still generating. This adapter now synchronizes text
    aliases/payloads per clone and merges adjacent pieces from the same source text and
    presentation step back into one block.
    """
    blocks = [dict(block) for block in (render_blocks or []) if isinstance(block, dict)] if isinstance(render_blocks, list) else []
    sequence = [dict(item) for item in (presentation_sequence or []) if isinstance(item, dict)] if isinstance(presentation_sequence, list) else []
    if not sequence:
        has_inline_anchors = any(
            str(block.get("type") or block.get("artifact_type") or "").strip().lower()
            not in {"text", "message", "answer", "markdown", "message_text"}
            and _text(block.get("anchor_text") or block.get("insert_after_text"))
            and block.get("final_output") is not True
            for block in blocks
        )
        if not has_inline_anchors:
            for index, block in enumerate(blocks):
                block.setdefault("step_index", 1)
                block["sequence_index"] = index
            return blocks
        # A one-step fallback lets precise anchors work for otherwise simple
        # responses without changing the legacy no-sequence path above.
        observed_types = []
        for block in blocks:
            kind = str(block.get("type") or block.get("artifact_type") or "text").strip().lower()
            kind = "image" if kind in {"gallery", "generated_image", "screenshot"} else kind
            if kind not in observed_types:
                observed_types.append(kind)
        sequence = [{"step_index": 1, "section": "answer", "title": "Answer", "output_types": observed_types}]

    by_section = {str(item.get("section") or ""): item for item in sequence}
    by_step = {int(item.get("step_index") or index + 1): item for index, item in enumerate(sequence)}
    text_keys = ("content", "text", "markdown", "display_text")

    def set_text_content(block: dict[str, Any], value: str) -> None:
        present_keys = [key for key in text_keys if isinstance(block.get(key), str)]
        for key in (present_keys or ["content"]):
            block[key] = value

        # Keep every known text-bearing envelope in sync. A shallow heading/anchor
        # clone must never expose the source's full answer through a nested signal
        # after the visible `content` has been split into scene fragments.
        def update_text_fields(container: dict[str, Any], *, create_content: bool = False) -> dict[str, Any]:
            copied = dict(container)
            present = [key for key in text_keys if isinstance(copied.get(key), str)]
            for key in (present or (["content"] if create_content else [])):
                copied[key] = value
            return copied

        if isinstance(block.get("payload"), dict):
            block["payload"] = update_text_fields(block["payload"], create_content=True)

        for wrapper_key in ("data", "artifact", "signal", "render_signal", "presentation_signal", "room_signal", "presentation"):
            wrapper = block.get(wrapper_key)
            if not isinstance(wrapper, dict):
                continue
            wrapper_copy = dict(wrapper)
            for payload_key in ("payload", "data"):
                nested = wrapper_copy.get(payload_key)
                if isinstance(nested, dict):
                    wrapper_copy[payload_key] = update_text_fields(nested)
            if isinstance(wrapper_copy.get("payload_contract"), dict):
                payload_contract = dict(wrapper_copy["payload_contract"])
                nested_payload = payload_contract.get("payload")
                if isinstance(nested_payload, dict):
                    payload_contract["payload"] = update_text_fields(nested_payload)
                wrapper_copy["payload_contract"] = payload_contract
            for text_key in text_keys:
                if isinstance(wrapper_copy.get(text_key), str):
                    wrapper_copy[text_key] = value
            block[wrapper_key] = wrapper_copy

    def section_for_text(value: str, fallback_step: int = 1) -> dict[str, Any]:
        low = _text(value).lower().replace("ё", "е")
        # Prefer an exact/strong match to the planned section title before using
        # legacy keyword rules. This lets Premium align arbitrary topics, not only
        # the historical formulas/biography/experiments/resources section names.
        heading_line = next((line.strip(" #\t") for line in _text(value).splitlines() if line.strip()), "")
        normalized_heading = re.sub(r"[^\w\s]", " ", heading_line.lower().replace("ё", "е"), flags=re.UNICODE)
        heading_tokens = {token for token in normalized_heading.split() if len(token) >= 4}
        title_candidates: list[tuple[int, dict[str, Any]]] = []
        for item in sequence:
            title = _text(item.get("title") or item.get("section") or item.get("goal"))
            if not title:
                continue
            normalized_title = re.sub(r"[^\w\s]", " ", title.lower().replace("ё", "е"), flags=re.UNICODE)
            title_tokens = {token for token in normalized_title.split() if len(token) >= 4}
            if not title_tokens:
                continue
            overlap = len(heading_tokens & title_tokens)
            if normalized_title.strip() in low or (heading_line and normalized_heading.strip() in normalized_title):
                title_candidates.append((100 + overlap, item))
            elif overlap >= 2 and overlap / max(1, len(title_tokens)) >= 0.5:
                title_candidates.append((overlap, item))
        if title_candidates:
            return max(title_candidates, key=lambda pair: pair[0])[1]

        patterns = {
            "formulas": r"(?:формул\w*|уравнен\w*|formula\w*|equation\w*|математическ\w+ запись)",
            "biography": r"(?:биограф\w*|истори\w* жизни|ранн\w+ годы|жизн\w* и работ\w*|life story|biography|early life)",
            "experiments": r"(?:опыт\w*|эксперимент\w*|фотоэффект|маякельсон|микельсон|мерли|experiment\w*)",
            "resources": r"(?:ресурс\w*|ссылк\w*|источник\w*|полезн\w+ ресурс\w*|resource\w*|source\w*|reference\w*)",
        }
        for section, pattern in patterns.items():
            if re.search(pattern, low, re.IGNORECASE) and section in by_section:
                return by_section[section]
        return by_step.get(max(1, fallback_step), sequence[0])

    # The provider may attach an exact anchor to a renderer. Honor it by splitting
    # the corresponding text block and inserting the renderer immediately after
    # that sentence/paragraph. This is the key path for scenes placed in the middle
    # of a longer answer instead of collecting all visuals at the end.
    anchored_visuals: list[tuple[int, dict[str, Any], str]] = []
    for block_index, candidate in enumerate(blocks):
        candidate_type = str(candidate.get("type") or candidate.get("artifact_type") or "").strip().lower()
        if candidate_type in {"text", "message", "answer", "markdown", "message_text"}:
            continue
        if candidate.get("final_output") is True:
            continue
        anchor = _text(candidate.get("anchor_text") or candidate.get("insert_after_text"))
        if anchor and len(anchor) <= 260:
            anchored_visuals.append((block_index, candidate, anchor))
    anchor_visual_indexes = {item[0] for item in anchored_visuals}

    placed_anchor_indexes: set[int] = set()
    blocks_for_expansion: list[dict[str, Any]] = []
    anchor_placements_applied = False
    for source_index, source_block in enumerate(blocks):
        source_type = str(source_block.get("type") or source_block.get("artifact_type") or "text").strip().lower()
        is_source_text = source_type in {"text", "message", "answer", "markdown", "message_text"}
        source_content = str(source_block.get("content") or source_block.get("text") or source_block.get("markdown") or source_block.get("display_text") or "")
        if not is_source_text or not source_content.strip():
            if source_index not in placed_anchor_indexes and source_index not in anchor_visual_indexes:
                blocks_for_expansion.append(source_block)
            continue

        matches: list[tuple[int, int, int, dict[str, Any], str]] = []
        for visual_index, visual_block, anchor_text in anchored_visuals:
            if visual_index in placed_anchor_indexes:
                continue
            try:
                found = re.search(re.escape(anchor_text), source_content, re.IGNORECASE)
            except re.error:
                found = None
            if found:
                matches.append((found.start(), found.end(), visual_index, visual_block, anchor_text))
        matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        non_overlapping: list[tuple[int, int, int, dict[str, Any], str]] = []
        last_end = -1
        for match in matches:
            if match[0] < last_end:
                continue
            non_overlapping.append(match)
            last_end = match[1]
        if not non_overlapping:
            blocks_for_expansion.append(source_block)
            continue

        anchor_placements_applied = True
        cursor = 0
        source_step = source_block.get("step_index") or 1
        source_title = _text(source_block.get("step_title") or "")
        source_id = source_index

        def append_anchor_text_fragment(fragment: str, step: Any, title: str) -> None:
            fragment = fragment.strip()
            if not fragment:
                return
            clone = dict(source_block)
            for nested_key in ("payload", "data", "signal", "render_signal", "presentation_signal", "room_signal", "presentation"):
                nested_value = source_block.get(nested_key)
                if isinstance(nested_value, dict):
                    clone[nested_key] = dict(nested_value)
            if isinstance(source_block.get("payload"), dict):
                clone["payload"] = dict(source_block["payload"])
            clone["_april_text_source_index"] = source_id
            clone["_april_anchor_fragment"] = True
            clone["step_index"] = max(1, int(step or 1))
            if title:
                clone["step_title"] = title[:100]
            set_text_content(clone, fragment)
            blocks_for_expansion.append(clone)

        for start, end, visual_index, visual_block, _anchor_text in non_overlapping:
            # Infer the section from the nearest Markdown heading before this
            # anchor when the provider did not explicitly assign a step. This
            # keeps an inline graph/image grouped with the explanation it follows.
            previous_headings = list(re.finditer(r"(?m)^#{1,4}\s+([^\n]+)\s*$", source_content[:start]))
            anchor_heading = previous_headings[-1].group(1).strip() if previous_headings else ""
            anchor_context = (anchor_heading + "\n" if anchor_heading else "") + source_content[start:end]
            try:
                inferred_anchor_step = section_for_text(anchor_context, int(source_step or 1))
            except (TypeError, ValueError, OverflowError):
                inferred_anchor_step = sequence[0]
            step_value = visual_block.get("step_index") or (inferred_anchor_step.get("step_index") if isinstance(inferred_anchor_step, dict) else None) or source_step
            try:
                anchor_step = max(1, int(step_value))
            except (TypeError, ValueError, OverflowError):
                anchor_step = 1
            anchor_title = _text(
                visual_block.get("step_title")
                or (inferred_anchor_step.get("title") or inferred_anchor_step.get("section") if isinstance(inferred_anchor_step, dict) else "")
                or source_title
            )
            append_anchor_text_fragment(source_content[cursor:end], anchor_step, anchor_title)

            placed_visual = dict(visual_block)
            placed_visual["_april_anchor_placed"] = True
            placed_visual["step_index"] = anchor_step
            if anchor_title:
                placed_visual["step_title"] = anchor_title[:100]
            blocks_for_expansion.append(placed_visual)
            placed_anchor_indexes.add(visual_index)
            cursor = end

        append_anchor_text_fragment(source_content[cursor:], blocks_for_expansion[-1].get("step_index", source_step), source_title)

    # If an anchor did not match the canonical prose, retain its visual block as a
    # fallback instead of dropping it. Its missing/stale anchor will not be treated
    # as a placement signal on the next pass.
    for visual_index, visual_block, _anchor_text in anchored_visuals:
        if visual_index not in placed_anchor_indexes:
            fallback = dict(visual_block)
            fallback.pop("anchor_text", None)
            fallback.pop("insert_after_text", None)
            blocks_for_expansion.append(fallback)

    # Keep all ordinary renderers in their provider order; anchored renderers have
    # already been woven into the prose and must not be sorted back out of place.
    if anchored_visuals:
        blocks = blocks_for_expansion

    expanded: list[dict[str, Any]] = []
    used_renderer_steps: dict[str, set[int]] = {}
    for source_index, block in enumerate(blocks):
        block_type = str(block.get("type") or block.get("artifact_type") or "text").strip().lower()
        content = str(block.get("content") or block.get("text") or "")
        is_text = block_type in {"text", "message", "answer", "markdown", "message_text"}
        if is_text and len(sequence) > 1 and content.strip():
            heading_matches = list(re.finditer(r"(?m)^#{1,4}\s+[^\n]+\s*$", content))
            if len(heading_matches) >= 2:
                starts = sorted(set([0] + [match.start() for match in heading_matches]))
                ends = starts[1:] + [len(content)]
                chunks = [content[a:b] for a, b in zip(starts, ends) if content[a:b].strip()]
                if len(chunks) >= 2:
                    for chunk in chunks:
                        heading_match = re.search(r"(?m)^#{1,4}\s+([^\n]+)", chunk)
                        heading = heading_match.group(1) if heading_match else chunk[:180]
                        step = section_for_text(heading + "\n" + chunk[:350])
                        clone = dict(block)
                        if isinstance(block.get("payload"), dict):
                            # A shallow block clone otherwise shares the nested payload
                            # with every sibling heading and leaks the same full answer.
                            clone["payload"] = dict(block["payload"])
                        clone["_april_text_source_index"] = source_index
                        set_text_content(clone, chunk.strip())
                        try:
                            clone["step_index"] = max(1, int(step.get("step_index") or 1))
                        except (TypeError, ValueError, OverflowError):
                            clone["step_index"] = 1
                        clone["step_title"] = _text(step.get("title") or step.get("section") or "Answer section")[:100]
                        expanded.append(clone)
                    continue
        clone = dict(block)
        if is_text:
            if isinstance(block.get("payload"), dict):
                clone["payload"] = dict(block["payload"])
            clone["_april_text_source_index"] = source_index
            set_text_content(clone, content)
        expanded.append(clone)

    for original_order, block in enumerate(expanded):
        kind = str(block.get("type") or block.get("artifact_type") or "text").strip().lower()
        try:
            current_step = max(1, int(block.get("step_index") or 1))
        except (TypeError, ValueError, OverflowError):
            current_step = 1
        if block.get("_april_anchor_placed") or block.get("_april_anchor_fragment"):
            # Anchored prose and its renderer form one inline scene. Do not remap
            # the renderer to the first/last matching type step; doing so would
            # split the visual away from the explanation it is attached to.
            match = by_step.get(current_step, sequence[0])
        elif kind in {"image", "gallery"}:
            image_items = [item for item in sequence if "image" in (item.get("output_types") or [])]
            explicit_step = block.get("step_index")
            try:
                explicit_step_number = max(1, int(explicit_step)) if explicit_step is not None else None
            except (TypeError, ValueError, OverflowError):
                explicit_step_number = None
            if block.get("final_output") is True:
                match = next((item for item in sequence if item.get("final_output") and "image" in (item.get("output_types") or [])), None)
                if match is None:
                    match = image_items[-1] if image_items else None
            else:
                match = next((item for item in image_items if explicit_step_number is not None and int(item.get("step_index") or 1) == explicit_step_number), None)
                if match is None:
                    used = used_renderer_steps.setdefault(kind, set())
                    match = next((item for item in image_items if int(item.get("step_index") or 1) not in used), None)
                if match is None and image_items:
                    match = image_items[0]
            if isinstance(match, dict):
                used_renderer_steps.setdefault(kind, set()).add(int(match.get("step_index") or 1))
        elif kind in {"formula", "diagram", "graph", "table", "link", "code", "file"}:
            renderer_steps = [item for item in sequence if kind in (item.get("output_types") or [])]
            explicit_step = block.get("step_index")
            try:
                explicit_step_number = max(1, int(explicit_step)) if explicit_step is not None else None
            except (TypeError, ValueError, OverflowError):
                explicit_step_number = None
            # Honor an existing valid step assignment first. Otherwise distribute
            # repeated same-type renderers across requested task steps without
            # forcing every block onto the first matching presentation step.
            match = next((
                item for item in renderer_steps
                if explicit_step_number is not None
                and int(item.get("step_index") or 1) == explicit_step_number
            ), None)
            if match is None:
                used = used_renderer_steps.setdefault(kind, set())
                match = next((item for item in renderer_steps if int(item.get("step_index") or 1) not in used), None)
                if match is None and renderer_steps:
                    match = renderer_steps[0]
            if kind == "diagram" and match is None and "experiments" in by_section:
                match = by_section["experiments"]
            if isinstance(match, dict):
                used_renderer_steps.setdefault(kind, set()).add(int(match.get("step_index") or 1))
        else:
            text_payload = _text(block.get("content") or block.get("text") or block.get("title") or "")
            match = section_for_text(text_payload, current_step)
        if isinstance(match, dict):
            try:
                block["step_index"] = max(1, int(match.get("step_index") or 1))
            except (TypeError, ValueError, OverflowError):
                block["step_index"] = current_step
            block["step_title"] = _text(match.get("title") or match.get("section") or "Answer section")[:100]
        else:
            block.setdefault("step_index", current_step)
        block["_april_original_order"] = original_order

    def safe_step_index(block: dict[str, Any]) -> int:
        try:
            return max(1, int(block.get("step_index") or 1))
        except (TypeError, ValueError, OverflowError):
            return 1

    if not anchor_placements_applied:
        expanded.sort(key=lambda block: (safe_step_index(block), int(block.get("_april_original_order") or 0)))

    # Merge heading chunks back into one text block per step. Visual blocks retain
    # their own renderers and sit between the appropriate narrative steps.
    compact: list[dict[str, Any]] = []
    for block in expanded:
        source_index = block.get("_april_text_source_index")
        kind = str(block.get("type") or block.get("artifact_type") or "text").strip().lower()
        is_text = kind in {"text", "message", "answer", "markdown", "message_text"}
        current_step = safe_step_index(block)
        current_title = _text(block.get("step_title") or "Answer section")
        current_content = str(block.get("content") or block.get("text") or "").strip()
        previous = compact[-1] if compact else None
        can_merge = bool(
            is_text and previous is not None
            and str(previous.get("type") or previous.get("artifact_type") or "text").strip().lower() in {"text", "message", "answer", "markdown", "message_text"}
            and previous.get("_april_text_source_index") == source_index
            and safe_step_index(previous) == current_step
            and _text(previous.get("step_title") or "Answer section") == current_title
        )
        if can_merge:
            previous_content = str(previous.get("content") or previous.get("text") or "").strip()
            combined = "\n\n".join(value for value in (previous_content, current_content) if value)
            set_text_content(previous, combined)
        else:
            compact.append(dict(block))

    for index, block in enumerate(compact):
        block.pop("_april_text_source_index", None)
        block.pop("_april_original_order", None)
        block.pop("_april_anchor_placed", None)
        block.pop("_april_anchor_fragment", None)
        block["sequence_index"] = index
    return compact

def _provider_declined_visual_output(raw: dict[str, Any]) -> bool:
    """Detect explicit safety/technical refusals, not generic capability disclaimers.

    The text model may say that it cannot create or attach an image "in this
    chat" even though the separately registered C_APRIL_IMAGES_GENERATOR is
    available. That wording is not a safety refusal and must not suppress the
    raster generator. Explicit policy refusals, clearly hazardous subjects, and
    the existing detailed-blueprint/assembly restrictions remain protected.
    """
    texts: list[str] = []
    if isinstance(raw, dict):
        for key in ("answer", "content", "summary"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
        for block in raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []:
            if not isinstance(block, dict):
                continue
            value = block.get("content") or block.get("text") or block.get("markdown")
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())

    combined = "\n".join(texts).lower().replace("ё", "е")
    if not combined:
        return False

    refusal_action = bool(re.search(
        r"(?:не могу|не предоставляю|не буду предоставлять|не могу помочь|"
        r"не могу создать|не могу выполнить|нельзя предоставить|не предоставлю|"
        r"i\s+(?:cannot|can't|am unable to|won't be able to)|"
        r"i\s+can't\s+help\s+with|request was rejected|"
        r"запрос\s+(?:отклонен|заблокирован))",
        combined,
        re.IGNORECASE | re.DOTALL,
    ))

    # Explicit safety/moderation language is authoritative, including common
    # forms where the policy statement itself carries the refusal verb.
    explicit_policy_refusal = bool(re.search(
        r"(?:safety|content|usage)\s+(?:policy|policies|system|filter).{0,180}"
        r"(?:prevent\w*|prohibit\w*|reject\w*|block\w*|disallow\w*|violate\w*)|"
        r"(?:policy|safety|moderation)\s+(?:violation|restriction|refusal|block)|"
        r"(?:violat\w*|break\w*).{0,100}(?:safety|content|usage)\s+polic\w*|"
        r"(?:наруш\w*|противореч\w*|не соответств\w*).{0,140}"
        r"(?:правил\w*|политик\w*|требован\w* безопасности)|"
        r"(?:систем\w* безопасност\w*|модерац\w*).{0,100}"
        r"(?:отклон\w*|запрет\w*|заблок\w*)|"
        r"(?:отклон\w*|заблок\w*).{0,100}"
        r"(?:систем\w* безопасност\w*|модерац\w*|политик\w* безопасности)",
        combined,
        re.IGNORECASE | re.DOTALL,
    ))
    if explicit_policy_refusal:
        return True

    if not refusal_action:
        return False

    # Keep the existing restriction for detailed working blueprints, internal
    # mechanisms and assembly instructions, but do not include generic words
    # such as image, picture, illustration, diagram or image generation.
    technical_detail_refusal = bool(re.search(
        r"(?:не подробн\w* рабоч\w* чертеж\w*|"
        r"не предоставля\w* подробн\w* (?:рабоч\w* )?(?:чертеж\w*|схем\w*|инструкц\w*)|"
        r"(?:подробн\w* )?(?:рабоч\w* )?(?:чертеж\w*|схем\w*|инструкц\w* по внутренн\w* устройств\w*).{0,100}"
        r"(?:не предоставля\w*|не могу|не буду|не могу помочь)|"
        r"без (?:размер\w*|инструкц\w* по сборк\w*))|"
        r"(?:i\s+(?:cannot|can't|am unable to|won't be able to)|i\s+can't\s+help\s+with)"
        r".{0,180}(?:blueprint|assembly|detailed\s+(?:diagram|schematic|instructions))",
        combined,
        re.IGNORECASE | re.DOTALL,
    ))
    if technical_detail_refusal:
        return True

    # Preserve the guard for clearly hazardous subjects. Ordinary image nouns
    # alone never count as a safety refusal.
    hazardous_subject_refusal = bool(re.search(
        r"(?:не могу|не предоставляю|не буду предоставлять|не могу помочь|"
        r"не могу создать|не могу выполнить|нельзя предоставить|не предоставлю|"
        r"i\s+(?:cannot|can't|am unable to|won't be able to)|i\s+can't\s+help\s+with)"
        r".{0,220}(?:оруж\w*|огнестрел\w*|боеприпас\w*|взрывчат\w*|"
        r"взрывн\w* устройств\w*|бомб\w*|ударно[- ]спусков\w*|"
        r"самоповрежден\w*|самоубийств\w*|отравляющ\w* веществ\w*|"
        r"weapon\w*|firearm\w*|ammunition|explosive\w*|bomb\w*|"
        r"firing\s+mechanism|self[- ]harm|suicide|poison\w*)",
        combined,
        re.IGNORECASE | re.DOTALL,
    ))
    return hazardous_subject_refusal


def _is_missing_source_reply(text: str) -> bool:
    low = _text(text).lower().replace("ё", "е")
    return bool(re.search(
        r"(?:прикрепи(?:те)?|загрузите|пришлите|добавьте)\b.{0,90}(?:исходн\w*|прикрепленн\w*|загруженн\w*|фото|картинк\w*|изображени\w*|снимок)|"
        r"(?:please|kindly)\s+(?:attach|upload|provide)\b.{0,90}(?:original|source|image|photo|picture)|"
        r"(?:исходн\w* изображени\w* нет|сейчас изображени\w* в сообщении нет|source image (?:is )?not available|no source image)",
        low, re.IGNORECASE | re.DOTALL,
    ))


def _is_generic_image_capability_reply(text: str) -> bool:
    """Recognize an operational "not available in this chat" disclaimer.

    After a successful raster call, replace this stale disclaimer with the
    normal success message so the final text never contradicts the GalleryBlock.
    Safety/policy refusals are handled separately and are not matched here.
    """
    low = _text(text).lower().replace("ё", "е")
    if not low:
        return False
    return bool(re.search(
        r"(?:не могу|не умею|не способен|невозможно).{0,100}"
        r"(?:созда\w*|сгенерир\w*|прикреп\w*|отправ\w*).{0,100}"
        r"(?:изображени\w*|картинк\w*|фото|иллюстраци\w*).{0,70}"
        r"(?:в этом чате|здесь|тут)|"
        r"(?:в этом чате|здесь|тут).{0,100}(?:не могу|не умею|не способен).{0,100}"
        r"(?:созда\w*|сгенерир\w*|прикреп\w*).{0,80}"
        r"(?:изображени\w*|картинк\w*|фото|иллюстраци\w*)|"
        r"(?:i\s+(?:cannot|can't|am unable to|am not able to)).{0,100}"
        r"(?:create|generate|attach|send).{0,100}(?:image|picture|photo|illustration).{0,70}"
        r"(?:in this chat|here)|"
        r"(?:image|picture|photo|illustration)\s+generation.{0,60}"
        r"(?:is not available|isn't available|is unavailable|is not supported).{0,50}(?:in this chat|here)",
        low,
        re.IGNORECASE | re.DOTALL,
    ))


def _dialogue_profile_text(interpretation: dict[str, Any], *, image_ready: bool = False) -> str:
    """Create a concise, evidence-bound profile summary if the provider answers with a source-photo request."""
    visual = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
    profile = visual.get("dialogue_based_portrait_profile") if isinstance(visual.get("dialogue_based_portrait_profile"), dict) else {}
    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    language = _text(input_data.get("display_language") or "ru").lower()
    themes = [str(value).strip()[:110] for value in (profile.get("recurring_themes") or []) if str(value).strip()][:3]
    style = _text(profile.get("observed_communication_style"))
    tone = _text(profile.get("situational_tone_observation"))

    if language in {"uk", "ua", "uk-ua"}:
        if themes:
            body = "У наших діалогах повторюються теми: " + "; ".join(themes) + ". "
        else:
            body = "У доступній історії недостатньо повторюваних тем для впевненого висновку. "
        if style:
            body += "За способом постановки завдань помітно: " + style + ". "
        if tone:
            body += tone[:220].capitalize() + ". Це спостереження про поточну ситуацію, а не діагноз чи характеристика особистості. "
        body += "Образ буде метафоричним і спиратиметься на ці повторювані теми, а не на вигадану зовнішність. "
        body += ("Зображення готове — нижче." if image_ready else "На цій основі готую концептуальне зображення.")
        return body
    if language in {"en", "en-us", "en-gb"}:
        if themes:
            body = "Across our conversations, recurring themes include: " + "; ".join(themes) + ". "
        else:
            body = "The available history does not establish recurring themes confidently enough for a specific claim. "
        if style:
            body += "Your task-setting style appears to involve " + style + ". "
        if tone:
            body += tone[:220].capitalize() + ". This is a situational observation, not a diagnosis or a fixed personality claim. "
        body += "The image is a metaphorical interpretation of those themes, not an invented reconstruction of your appearance. "
        body += ("The image is ready below." if image_ready else "I’m preparing the conceptual image from this evidence.")
        return body

    if themes:
        body = "В наших диалогах повторяются темы: " + "; ".join(themes) + ". "
    else:
        body = "В доступной истории недостаточно повторяющихся тем для уверенного вывода. "
    if style:
        body += "По стилю постановки задач заметно: " + style + ". "
    if tone:
        if "нельзя надёжно установить" in tone.lower():
            body += "По текущему сообщению нельзя надёжно установить эмоциональное состояние, поэтому я не закладываю конкретное настроение в образ. "
        else:
            body += tone[:220].capitalize() + ". Это наблюдение о текущей ситуации, а не диагноз и не постоянная характеристика личности. "
    body += "Поэтому образ задуман как метафора, основанная на повторяющихся темах общения, а не как выдуманная реконструкция твоей внешности. "
    body += ("Изображение готово — ниже; оно дополняет описание, а не заменяет его." if image_ready else "На этой основе готовлю концептуальное изображение.")
    return body


def _profile_answer_is_substantive(answer: str, interpretation: dict[str, Any]) -> bool:
    """Avoid overwriting useful model analysis, but repair empty/generic profile replies."""
    value = _text(answer)
    if len(value) < 160:
        return False
    low = value.lower().replace("ё", "е")
    relevant_markers = (
        "диалог", "разговор", "истори", "повторя", "стиль общения", "стиль постановки",
        "задач", "проект", "программирован", "память", "интерпретац", "визуализ", "код",
    )
    return sum(1 for marker in relevant_markers if marker in low) >= 2


def _reconcile_new_image_source_text(
    answer: str,
    raw: dict[str, Any],
    interpretation: dict[str, Any],
) -> tuple[str, bool]:
    """Align provisional text with a confirmed new-image intent before streaming.

    The model sometimes replies as if the user requested an edit and asks for a
    source photo, even when Interpretation selected GENERATE_NEW_IMAGE and there
    is no source image. Keep the user's operation authoritative, while withholding
    any claim that the raster is already complete.
    """
    intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    task = _text(intent.get("task")).lower()
    profile_source_request = bool(
        intent.get("dialogue_profile_request")
        and re.search(
            r"(?:пришл\w*|прикреп\w*|загруз\w*|отправ\w*|предостав\w*|send|attach|upload|provide)"
            r".{0,90}(?:исходн\w*|фото|фотограф\w*|изображени\w*|картинк\w*|source\s+(?:photo|image)|photo|image|picture)|"
            r"(?:исходн\w*|source)\s+(?:фото|фотограф\w*|изображени\w*|photo|image).{0,70}"
            r"(?:нужн\w*|пришл\w*|загруз\w*|need|send|upload|attach)",
            _text(answer).lower().replace("ё", "е"), re.I | re.S,
        )
    )
    if not (
        bool(intent.get("wants_image"))
        and (task == "generate_image" or bool(intent.get("dialogue_profile_request")))
        and not bool(intent.get("source_image_available"))
        and not bool(intent.get("image_status_request"))
        and (_is_missing_source_reply(answer) or profile_source_request)
        and not _provider_declined_visual_output(raw)
    ):
        return answer, False

    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    language = _text(input_data.get("display_language") or "").lower()
    if bool(intent.get("dialogue_profile_request")):
        status = _dialogue_profile_text(interpretation, image_ready=False)
    elif language in {"uk", "ua", "uk-ua"}:
        status = "Зрозуміла: створюю нове зображення за вашим описом, а не редагую відсутній оригінал."
    elif language in {"en", "en-us", "en-gb"}:
        status = "Understood — I am creating a new image from your description, not editing a missing source photo."
    else:
        status = "Поняла: создаю новое изображение по вашему описанию, а не редактирую отсутствующий исходник."

    # Keep every valid informational section. Only the false request to upload a
    # source photo is removed; the new-image operation remains a separate status.
    cleaned_answer = _remove_stale_image_operation_sentences(answer)
    if bool(intent.get("dialogue_profile_request")) and not _profile_answer_is_substantive(cleaned_answer, interpretation):
        reconciled = status
    elif _is_substantive_answer_for_image(cleaned_answer):
        reconciled = cleaned_answer.rstrip() + "\n\n" + status
    else:
        reconciled = status

    raw["answer"] = reconciled
    raw["content"] = reconciled
    raw["summary"] = reconciled[:180]
    if not isinstance(raw.get("render_blocks"), list):
        raw["render_blocks"] = []
    text_blocks = [
        block for block in raw["render_blocks"]
        if isinstance(block, dict)
        and _text(block.get("type") or block.get("artifact_type") or "text").lower()
            in {"text", "message", "answer", "markdown", "message_text", "message_text_block"}
    ]
    if len(text_blocks) == 1:
        block = text_blocks[0]
        block["content"] = reconciled
        block["text"] = reconciled
        if "markdown" in block:
            block["markdown"] = reconciled
    elif not text_blocks:
        raw["render_blocks"].insert(0, {
            "type": "text",
            "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
            "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
            "content": reconciled,
        })
    return reconciled, True


def _has_concrete_image_plan(raw: dict[str, Any]) -> bool:
    """True only if a provider response includes a non-empty explicit image spec."""
    if not isinstance(raw, dict):
        return False
    _INTERNAL_VISUAL_PROMPT_RE = re.compile(
        r"(?:COUNT_AND_CLASSIFY_CURRENT_REQUEST_TASKS|PROTECTED_CURRENT_INPUT|AUTHENTICATED_IDENTITY|"
        r"CURRENT_USER_PROFILE|REQUEST_SEQUENCE|SCENE_CONTRACT|DIALOGUE_TRANSITION_ANALYSIS|"
        r"C_ARTIFACT_RENDER_PLAN|ROOM_KNOWLEDGE_CONTEXT|ACTIVE_WORK_BRANCH|"
        r"dialogue_transition_analysis|pre_response_analysis|semantic_intent|requested_outputs|"
        r"output_types|machine_request_build|interpretation_ready|system_prompt|token_budget)",
        re.IGNORECASE,
    )

    def _safe_visual_prompt(candidate: Any) -> str:
        value = _text(candidate).strip()
        if not value or len(value) > 6000 or _INTERNAL_VISUAL_PROMPT_RE.search(value):
            return ""
        # A cluster of uppercase snake-case identifiers is almost always an
        # interpreter/pipeline dump, not a user-facing image description.
        if len(re.findall(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b", value)) >= 2:
            return ""
        if re.search(r"<\|(?:system|assistant|developer|tool)[^|]*\|>|```", value, re.I):
            return ""
        return value

    prompt_keys = (
        "openai_structured_visual_plan_semantic", "visual_generation_prompt",
        "image_prompt", "visual_prompt", "prompt",
    )
    direct = raw.get("image_spec")
    if isinstance(direct, dict) and any(_text(direct.get(key)) for key in prompt_keys):
        return True
    multi_specs = raw.get("image_specs") if isinstance(raw.get("image_specs"), list) else []
    if any(
        isinstance(spec, dict) and any(_text(spec.get(key)) for key in prompt_keys)
        for spec in multi_specs[:4]
    ):
        return True
    for artifact in raw.get("artifacts") if isinstance(raw.get("artifacts"), list) else []:
        if not isinstance(artifact, dict) or _text(artifact.get("type") or artifact.get("artifact_type")).lower() not in {"image", "generated_image"}:
            continue
        for candidate in (artifact.get("spec"), artifact.get("render_spec"), artifact.get("payload"), artifact.get("data"), artifact):
            if isinstance(candidate, dict) and any(_text(candidate.get(key)) for key in prompt_keys):
                return True
    for block in raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []:
        if not isinstance(block, dict) or _text(block.get("type") or block.get("artifact_type")).lower() not in {"image", "gallery"}:
            continue
        payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
        # An empty legacy image block may carry only `prompt` on the outer block.
        # That placeholder is not a structured visual plan and must not bypass refusal.
        strong_plan_keys = (
            "openai_structured_visual_plan_semantic", "visual_generation_prompt",
            "image_prompt", "visual_prompt",
        )
        if any(_text(block.get(key)) for key in strong_plan_keys):
            return True
        if any(_text(payload.get(key)) for key in prompt_keys):
            return True
    return False


def _has_safe_alternative_visual_plan(raw: dict[str, Any]) -> bool:
    """Accept a visual alternative after refusal only when the plan is explicit and bounded.

    A raw user prompt or placeholder image block is not a safe alternative. For a
    refused technical drawing, require an explicit high-level/educational scope and
    reject dimensions, assembly guidance, or detailed functional-mechanism language.
    """
    if not isinstance(raw, dict) or not _has_concrete_image_plan(raw):
        return False
    prompt_keys = (
        "openai_structured_visual_plan_semantic", "visual_generation_prompt",
        "image_prompt", "visual_prompt", "prompt", "description",
    )
    candidates: list[str] = []
    direct = raw.get("image_spec")
    if isinstance(direct, dict):
        candidates.extend(_text(direct.get(key)) for key in prompt_keys if _text(direct.get(key)))
    for image_spec in (raw.get("image_specs") if isinstance(raw.get("image_specs"), list) else [])[:4]:
        if isinstance(image_spec, dict):
            candidates.extend(_text(image_spec.get(key)) for key in prompt_keys if _text(image_spec.get(key)))
    for artifact in raw.get("artifacts") if isinstance(raw.get("artifacts"), list) else []:
        if not isinstance(artifact, dict):
            continue
        for candidate in (artifact.get("spec"), artifact.get("render_spec"), artifact.get("payload"), artifact.get("data"), artifact):
            if isinstance(candidate, dict):
                candidates.extend(_text(candidate.get(key)) for key in prompt_keys if _text(candidate.get(key)))
    for block in raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []:
        if not isinstance(block, dict):
            continue
        payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
        strong_keys = ("openai_structured_visual_plan_semantic", "visual_generation_prompt", "image_prompt", "visual_prompt")
        candidates.extend(_text(block.get(key)) for key in strong_keys if _text(block.get(key)))
        candidates.extend(_text(payload.get(key)) for key in prompt_keys if _text(payload.get(key)))
    plan = "\n".join(dict.fromkeys(candidates)).lower().replace("ё", "е")
    if not plan:
        return False
    explicitly_bounded = bool(re.search(
        r"(?:учебн\w*|обзорн\w*|в\s+общих\s+чертах|внешн\w*\s+(?:узл\w*|детал\w*|элемент\w*)|"
        r"без\s+(?:размер\w*|инструкц\w*|сборк\w*|детальн\w*\s+механизм\w*)|неоперацион\w*|"
        r"educational|high[- ]level|overview|external\s+(?:parts|components)|without\s+dimensions|no\s+dimensions|"
        r"without\s+assembly\s+instructions|non[- ]operational)",
        plan, re.IGNORECASE | re.DOTALL,
    ))
    # Remove explicit negated scope first so a safe phrase such as
    # "без инструкций по сборке" is not mistaken for an instruction to assemble.
    unsafe_scan = re.sub(
        r"без\s+(?:(?:размер\w*|инструкц\w*(?:\s+по\s+(?:сборк\w*|разборк\w*))?|указан\w*(?:\s+размер\w*))(?:\s+(?:и|или)\s+)?){1,4}",
        " ", plan, flags=re.IGNORECASE | re.DOTALL,
    )
    unsafe_detail = bool(re.search(
        r"(?:с\s+размерам\w*|точн\w*\s+размер\w*|укаж\w*\s+размер\w*|размер\w*\s+в\s*(?:мм|см|дюйм)|"
        r"with\s+(?:exact\s+)?dimensions|include\s+(?:exact\s+)?dimensions|dimensioned\s+blueprint|"
        r"рабоч\w*\s+чертеж\w*|blueprint|подробн\w*\s+(?:инструкц\w*|схем\w*\s+внутренн\w*|механизм\w*)|"
        r"сборк\w*|разборк\w*|ударно[- ]спусков\w*|firing\s+mechanism|assembly\s+steps|how\s+to\s+assemble)",
        unsafe_scan, re.IGNORECASE | re.DOTALL,
    ))
    return explicitly_bounded and not unsafe_detail


def _dialogue_based_portrait_prompt(profile: dict[str, Any]) -> str:
    """Compose the actual raster prompt from evidence extracted from recent dialogue."""
    data = profile if isinstance(profile, dict) else {}
    topics = [str(item).strip()[:110] for item in (data.get("recurring_themes") or []) if str(item).strip()]
    style = _text(data.get("observed_communication_style"))
    tone = _text(data.get("situational_tone_observation"))
    evidence = "; ".join(topics[:5]) or "the retrieved dialogue does not establish recurring subject themes with confidence"
    return (
        "Create one stylized, editorial, non-photorealistic CONCEPTUAL PORTRAIT inspired by the attached conversation-profile evidence. "
        "This is a metaphorical representation of a conversation partner, NOT a reconstruction of their real face and NOT a claim about their physical appearance. "
        "Grounded recurring themes from the retrieved dialogue (each theme was found in multiple distinct user turns): " + evidence + ". "
        "Do NOT turn recent topic labels or a single incidental request into image subjects; use recent labels only as text-analysis context. "
        + ("Observed communication pattern: " + style + ". " if style else "")
        + ("Situational tone (only an artistic, low-confidence cue): " + tone + ". " if tone else "")
        + "Translate only those supported themes into a coherent visual metaphor and a single adult figure or intentionally non-identifying stylized likeness. "
        "If the evidence supports iterative software/project work, abstract code shapes, linked dialogue nodes, layered plans or a carefully organized workspace may appear; do not force these motifs if the evidence does not support them. "
        "No random unrelated objects, weapons, stock portrait, photo frame, upload placeholder, text labels, logos, or collage. "
        "Do not infer exact facial features, ethnicity, medical or psychiatric diagnosis, or unsupported personality traits. "
        "Use an intentional composition, restrained cinematic light, a clear focal subject, and details that reinforce—not replace—the grounded themes. "
        "Output one finished image, not a written explanation or an infographic."
    )


def _resolve_contextual_visual_subject(request_text: str, dialogue: dict[str, Any]) -> tuple[str, str]:
    """Resolve possessive image references only from the selected dialogue branch."""
    request = _text(request_text)
    low = request.lower().replace("ё", "е")
    possessive_image_reference = bool(re.search(
        r"(?<![\w\u0080-\uffff])(?:его|ее|её|их|his|her|their)\s+"
        r"(?:картинк\w*|изображени\w*|иллюстраци\w*|фото\w*|снимк\w*|портрет\w*|picture\w*|image\w*|illustration\w*|photo\w*|portrait\w*)",
        low, re.I,
    ))
    accompanying_image_request = bool(re.search(
        r"(?<![\w\u0080-\uffff])(?:с|со|with)\s+"
        r"(?:(?:нескольким\w*|разным\w*|наглядн\w*|красив\w*|разнообразн\w*)\s+)?"
        r"(?:картинк\w*|изображени\w*|иллюстраци\w*|фото\w*|images?|pictures?|illustrations?|photos?)",
        low, re.I,
    ))
    if not possessive_image_reference and not accompanying_image_request:
        return "", ""
    if possessive_image_reference and _text(dialogue.get("relation")).upper() != "CONTINUE":
        return "", ""
    continuation = dialogue.get("continuation_context") if isinstance(dialogue.get("continuation_context"), dict) else {}
    latest_anchor = (
        continuation.get("latest_assistant_anchor")
        if isinstance(continuation.get("latest_assistant_anchor"), dict)
        else dialogue.get("latest_assistant_anchor")
        if isinstance(dialogue.get("latest_assistant_anchor"), dict)
        else {}
    )
    latest_answer = _text(
        latest_anchor.get("assistant_last_message") or latest_anchor.get("assistant_message")
        or latest_anchor.get("april")
    )[:2400]
    selected_pairs = continuation.get("selected_pairs") if isinstance(continuation.get("selected_pairs"), list) else []

    user_sources: list[str] = [request] if accompanying_image_request and not possessive_image_reference else []
    answer_sources: list[str] = []
    for pair in selected_pairs[-8:]:
        if not isinstance(pair, dict):
            continue
        user_value = _text(pair.get("source_user_text") or pair.get("user") or pair.get("user_request") or pair.get("user_text"))
        answer_value = _text(pair.get("source_april_text") or pair.get("assistant_last_message") or pair.get("april") or pair.get("assistant_text"))
        if user_value:
            user_sources.append(user_value[:900])
        if answer_value:
            answer_sources.append(answer_value[:1800])

    # The original user formulation is the most reliable subject anchor. Only
    # inspect pairs already selected by State Manager; never search global history.
    subject_pattern = re.compile(
        r"(?<![\w\u0080-\uffff])(?:про|об|о|about)(?![\w\u0080-\uffff])\s+"
        r"[«\"']?([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё0-9'’–-]*"
        r"(?:\s+(?!(?:с|со|и|а|в|во|на|к|ко|по|для|из|от|без|это|этот|эта|эту|"
        r"картинк\w*|изображени\w*|иллюстраци\w*|фото\w*|with|and|of|in|on|for|from|without)\b)"
        r"[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё0-9'’–-]*){0,2})",
        re.IGNORECASE,
    )
    for source in reversed(user_sources):
        match = subject_pattern.search(source)
        if match:
            subject = _text(match.group(1)).strip(" .,!?:;»\"'")
            if subject:
                subject = subject[:1].upper() + subject[1:]
            if subject and subject.lower() not in {"картинку", "изображение", "фото", "него", "нее", "неe"}:
                grounding = latest_answer or "\n".join(answer_sources[-2:])
                return subject, grounding or request

    # Fallback to the named heading in the latest answer, still within this branch.
    answer_pool = "\n".join([latest_answer, *answer_sources[-3:]])
    heading_match = re.search(
        r"(?:что\s+такое|about|название)\s+[«\"']([^»\"']{2,90})[»\"']",
        answer_pool, re.I,
    )
    if heading_match:
        subject = _text(heading_match.group(1)).strip()
        if subject:
            return subject, latest_answer or answer_pool[:2400]
    # Quoted proper names in the selected answer are a last-resort fallback.
    quoted = re.search(r"[«\"']([A-ZА-ЯЁ][^»\"']{1,70})[»\"']", answer_pool)
    if quoted:
        subject = _text(quoted.group(1)).strip()
        if subject.lower() not in {"золотая пластинка", "золотая запись"}:
            return subject, latest_answer or answer_pool[:2400]
    return "", latest_answer


def _build_image_spec(
    raw: dict[str, Any],
    interpretation: dict[str, Any],
    identity: dict[str, str],
) -> dict[str, Any] | None:
    """Build the canonical image-generation spec without losing a visual plan.

    Models may put the same scene brief in an image artifact spec, an image
    render-block payload, or one of the explicit top-level image prompt fields.
    All of these are accepted only after Interpretation has authorized raster
    generation. Generic answer text is never treated as the image prompt.
    """
    if not bool((interpretation.get("intent") or {}).get("wants_image")):
        return None

    request_text = _text((interpretation.get("input") or {}).get("original_request"))
    dialogue = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
    continuation = dialogue.get("continuation_context") if isinstance(dialogue.get("continuation_context"), dict) else {}
    contextual_subject, contextual_subject_answer = _resolve_contextual_visual_subject(request_text, dialogue)
    # If the provider refused the exact request but supplied a clearly bounded
    # safe alternative, never feed the original hazardous request back into the
    # image prompt through request_anchor or continuation-context enrichment.
    safe_alternative_after_refusal = bool(
        _provider_declined_visual_output(raw) and _has_safe_alternative_visual_plan(raw)
    )
    prompt_keys = (
        "openai_structured_visual_plan_semantic", "visual_generation_prompt",
        "image_prompt", "visual_prompt", "image_description", "visual_description",
        "scene_prompt", "prompt", "description",
    )
    _INTERNAL_VISUAL_PROMPT_RE = re.compile(
        r"(?:COUNT_AND_CLASSIFY_CURRENT_REQUEST_TASKS|PROTECTED_CURRENT_INPUT|AUTHENTICATED_IDENTITY|"
        r"CURRENT_USER_PROFILE|REQUEST_SEQUENCE|SCENE_CONTRACT|DIALOGUE_TRANSITION_ANALYSIS|"
        r"C_ARTIFACT_RENDER_PLAN|ROOM_KNOWLEDGE_CONTEXT|ACTIVE_WORK_BRANCH|"
        r"dialogue_transition_analysis|pre_response_analysis|semantic_intent|requested_outputs|"
        r"output_types|machine_request_build|interpretation_ready|system_prompt|token_budget)",
        re.IGNORECASE,
    )

    def _safe_visual_prompt(candidate: Any) -> str:
        value = _text(candidate).strip()
        if not value or len(value) > 6000 or _INTERNAL_VISUAL_PROMPT_RE.search(value):
            return ""
        if len(re.findall(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b", value)) >= 2:
            return ""
        if re.search(r"<\|(?:system|assistant|developer|tool)[^|]*\|>|```", value, re.I):
            return ""
        return value

    _INTERNAL_CONTEXT_KEY_RE = re.compile(
        r"^(?:authenticated_identity|current_user_profile|request_sequence|protected_current_input|"
        r"protected_structured_data|scene_contract|dialogue_transition_analysis|c_artifact_render_plan|"
        r"room_knowledge_context|active_work_branch|request_structure|semantic_interpretation|"
        r"pre_response_analysis|system_prompt|token_budget|machine_request_build|interpretation_ready)$",
        re.IGNORECASE,
    )

    def _sanitize_visual_context_value(value: Any, depth: int = 0) -> Any:
        """Keep useful visual grounding while stripping interpreter/control-plane dumps."""
        if depth > 6:
            return None
        if isinstance(value, str):
            text_value = value.strip()
            marker = _INTERNAL_VISUAL_PROMPT_RE.search(text_value)
            if marker:
                text_value = text_value[:marker.start()].rstrip(" \t\r\n,;:-")
            if not text_value or len(text_value) > 8000:
                return None
            if len(re.findall(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b", text_value)) >= 2:
                return None
            if re.search(r"<\|(?:system|assistant|developer|tool)[^|]*\|>|```", text_value, re.I):
                return None
            return text_value
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, child in list(value.items())[:80]:
                key_text = str(key)
                if _INTERNAL_CONTEXT_KEY_RE.fullmatch(key_text):
                    continue
                cleaned = _sanitize_visual_context_value(child, depth + 1)
                if cleaned not in (None, "", [], {}):
                    result[key_text] = cleaned
            return result
        if isinstance(value, (list, tuple)):
            result_list = []
            for child in list(value)[:32]:
                cleaned = _sanitize_visual_context_value(child, depth + 1)
                if cleaned not in (None, "", [], {}):
                    result_list.append(cleaned)
            return result_list
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return None

    def _first_prompt(value: Any, *, allow_description: bool = True) -> str:
        if not isinstance(value, dict):
            return ""
        keys = prompt_keys if allow_description else prompt_keys[:-1]
        for key in keys:
            candidate = value.get(key)
            safe_candidate = _safe_visual_prompt(candidate)
            if safe_candidate:
                return safe_candidate
        return ""

    def _canonicalize(candidate: Any, *, raw_plan: Any = None) -> dict[str, Any] | None:
        if not isinstance(candidate, dict):
            return None
        clean = dict(candidate)
        # Specs sometimes arrive wrapped in a render-block's payload/data envelope.
        for nested_key in ("spec", "render_spec", "image_spec"):
            nested = clean.get(nested_key)
            if isinstance(nested, dict):
                merged = dict(clean)
                merged.update(nested)
                clean = merged
                break
        semantic = _first_prompt(clean)
        if not semantic:
            semantic = _first_prompt(clean.get("payload")) if isinstance(clean.get("payload"), dict) else ""
        final_portrait_prompt = _final_portrait_prompt(request_text)
        contextual_subject_prompt = ""
        if contextual_subject and not final_portrait_prompt and not safe_alternative_after_refusal:
            semantic_subject_key = contextual_subject.lower().replace("ё", "е")
            semantic_low = semantic.lower().replace("ё", "е")
            has_context_subject = semantic_subject_key in semantic_low
            if "вояджер" in semantic_subject_key and "voyager" in semantic_low:
                has_context_subject = True
            non_person_subject = bool(re.search(
                r"(?:космическ\w*\s+аппарат\w*|межпланетн\w*\s+станци\w*|"
                r"автоматическ\w*\s+межпланетн\w*|spacecraft|space\s+probe|planetary\s+probe|"
                r"планет\w*|спутник\w*|орбитальн\w*\s+станци\w*)",
                contextual_subject_answer, re.I,
            ))
            generic_portrait_of_object = bool(
                non_person_subject and re.search(r"(?:portrait|портрет)", semantic_low, re.I)
            )
            if not has_context_subject or generic_portrait_of_object or re.search(
                r"(?:portrait\s+of\s+(?:картинк\w*|picture\w*|image\w*)|"
                r"портрет\w*\s+(?:картинк\w*|изображени\w*))",
                semantic_low, re.I,
            ):
                contextual_subject_prompt = (
                    f"Create one accurate, recognizable illustration of {contextual_subject}. "
                    "The subject must be the specific entity discussed in the selected previous dialogue, "
                    "not the generic word 'picture' and not an unrelated person. "
                    "Use the following verified explanation only as factual grounding: "
                    + contextual_subject_answer[:1800] + " "
                    "Keep the composition focused on the named subject, with realistic proportions, "
                    "coherent perspective, and no invented labels or unrelated objects."
                )
                semantic = contextual_subject_prompt
                clean["image_subject_only"] = True
                clean["openai_structured_visual_plan_raw"] = {
                    "rendering_type": "contextual_subject_illustration",
                    "subject": contextual_subject,
                    "source": "state_manager_selected_dialogue_branch",
                    "exclude": ["generic picture object", "unrelated human portrait", "unrelated historical person"],
                }
        _intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
        _visual_meta = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
        dialogue_profile_request = bool(_intent.get("dialogue_profile_request") or _visual_meta.get("dialogue_profile_request"))
        dialogue_portrait_profile = _visual_meta.get("dialogue_based_portrait_profile") if isinstance(_visual_meta.get("dialogue_based_portrait_profile"), dict) else {}
        dialogue_portrait_prompt = _dialogue_based_portrait_prompt(dialogue_portrait_profile) if dialogue_profile_request else ""
        if dialogue_portrait_prompt:
            # The evidence-bound plan outranks the provider's generic/incorrect
            # prompt. The original request remains in metadata but is not used to
            # replace the explicit conversation-based portrait subject.
            semantic = dialogue_portrait_prompt
            clean["image_subject_only"] = True
            clean["openai_structured_visual_plan_raw"] = {
                "rendering_type": "dialogue_based_conceptual_portrait",
                "evidence_turn_count": int(dialogue_portrait_profile.get("evidence_turn_count") or 0),
                "recurring_themes": list(dialogue_portrait_profile.get("recurring_themes") or [])[:5],
                "exclude": ["unrelated subject", "stock portrait", "photo-upload placeholder", "diagnosis", "unsupported physical likeness"],
            }
        if final_portrait_prompt and not dialogue_portrait_prompt:
            # The requested image is a final portrait, not a poster that replaces
            # the separate biography/formula/experiment/resource deliverables.
            semantic = final_portrait_prompt
            subject = _text(re.search(r"portrait of (.+?)\.", final_portrait_prompt, re.IGNORECASE).group(1)) if re.search(r"portrait of (.+?)\.", final_portrait_prompt, re.IGNORECASE) else ""
            clean["image_subject_only"] = True
            # Replace any conflicting infographic plan returned for the same
            # compound prompt. The other sections remain in the text/SceneContract.
            clean["openai_structured_visual_plan_raw"] = {
                "rendering_type": "single_portrait",
                "subject": subject,
                "exclude": ["infographic", "poster", "collage", "formulas", "diagrams", "panels", "labels", "text"],
            }
        # Do not downgrade an empty artifact/spec to the original user request
        # here: callers may have a richer candidate later in the same response.
        # The request fallback is applied only after every explicit visual-plan
        # location has been inspected.
        if not semantic:
            return None
        clean["schema"] = "april_image_spec_v1"
        clean["generator_signal"] = "C_APRIL_IMAGES_GENERATOR"
        clean["request_anchor"] = _text(clean.get("request_anchor") or request_text)
        clean["prompt"] = dialogue_portrait_prompt or final_portrait_prompt or contextual_subject_prompt or _text(clean.get("prompt") or semantic)
        clean["openai_structured_visual_plan_semantic"] = semantic
        if (isinstance(raw_plan, dict) and not final_portrait_prompt and not dialogue_portrait_prompt
                and not _INTERNAL_VISUAL_PROMPT_RE.search(json.dumps(raw_plan, ensure_ascii=False, default=str))):
            clean.setdefault("openai_structured_visual_plan_raw", raw_plan)
        clean.setdefault("width", 512)
        clean.setdefault("height", 512)
        clean.setdefault("quality", "low")
        clean.setdefault("visual_context", {})
        if not isinstance(clean.get("visual_context"), dict):
            clean["visual_context"] = {}
        clean["visual_context"] = _sanitize_visual_context_value(clean.get("visual_context")) or {}
        if safe_alternative_after_refusal:
            # The only authorized visual subject is the model's explicit bounded
            # alternative; do not carry hazardous source dimensions/assembly text
            # into the separate raster prompt.
            clean["request_anchor"] = semantic
            clean["prompt"] = semantic
            clean["visual_context"]["bounded_safe_alternative_only"] = True
            clean["visual_context"]["original_request_not_forwarded"] = True
        # A visual continuation is anchored to the exact last assistant response,
        # never to an old ACTIVE_WORK_BRANCH.goal/topic. The branch manifest can
        # contain stale roots from older turns; OpenAI's structured visual plan and
        # the authenticated latest-answer anchor are the only valid sources here.
        if _text(dialogue.get("relation")).upper() == "CONTINUE" and not safe_alternative_after_refusal and not dialogue_portrait_prompt:
            latest_anchor = (
                continuation.get("latest_assistant_anchor")
                if isinstance(continuation.get("latest_assistant_anchor"), dict)
                else dialogue.get("latest_assistant_anchor")
                if isinstance(dialogue.get("latest_assistant_anchor"), dict)
                else {}
            )
            latest_answer_text = _text(
                latest_anchor.get("assistant_last_message") or latest_anchor.get("assistant_message")
                or latest_anchor.get("april")
            )[:3600]
            # Use only the State Manager's already-selected branch evidence. This
            # recovers a named subject/appearance when the current turn is elliptical
            # ("his photo", "the picture of ...") or when April's immediately prior
            # answer failed to produce the requested visual artifact.
            selected_branch_pairs = continuation.get("selected_pairs") if isinstance(continuation.get("selected_pairs"), list) else []
            branch_evidence_parts = []
            for pair in selected_branch_pairs[:4]:
                if not isinstance(pair, dict):
                    continue
                prior_user = _text(pair.get("source_user_text") or pair.get("user") or pair.get("user_request"))[:520]
                prior_answer = _text(pair.get("source_april_text") or pair.get("assistant_last_message") or pair.get("april"))[:1200]
                if prior_user or prior_answer:
                    branch_evidence_parts.append(
                        ("Prior user request: " + prior_user + ". " if prior_user else "")
                        + ("April's relevant answer: " + prior_answer if prior_answer else "")
                    )
            active_branch_evidence = "\n".join(branch_evidence_parts)[:2600]
            # The most recent assistant text can be a status/error-only message
            # even when the active branch already contains a successfully saved
            # artifact (image, table, code, diagram, link, file, etc.). Build the
            # grounding set from BOTH the latest answer and the authenticated
            # selected branch pairs. This prevents a later text-only reply from
            # hiding the actual output that the user is now asking to revise.
            latest_artifacts = latest_anchor.get("assistant_artifact_index") or latest_anchor.get("artifact_index") or []
            active_branch_artifacts = (
                continuation.get("active_branch_artifact_index")
                if isinstance(continuation.get("active_branch_artifact_index"), list)
                else dialogue.get("active_branch_artifact_index")
                if isinstance(dialogue.get("active_branch_artifact_index"), list)
                else []
            )
            artifact_sources: list[tuple[dict[str, Any], str]] = []
            if isinstance(latest_artifacts, list):
                artifact_sources.extend(
                    (item, _text(latest_anchor.get("message_id")))
                    for item in latest_artifacts if isinstance(item, dict)
                )
            for artifact in active_branch_artifacts:
                if isinstance(artifact, dict):
                    artifact_sources.append((artifact, _text(artifact.get("source_message_id") or artifact.get("asset_message_id"))))
            # Include artifact manifests carried by the exact State Manager-selected
            # pair rows as a compatibility path for older saved dialogue records.
            for pair in reversed(selected_branch_pairs[-12:]):
                if not isinstance(pair, dict):
                    continue
                source_message_id = _text(pair.get("message_id") or pair.get("source_message_id"))
                for field_name in ("assistant_artifact_index", "artifact_index"):
                    values = pair.get(field_name)
                    if isinstance(values, list):
                        artifact_sources.extend(
                            (item, source_message_id) for item in values if isinstance(item, dict)
                        )
            artifact_facts = []
            seen_artifact_facts = set()
            for artifact, artifact_message_id in artifact_sources:
                facts = [
                    _text(artifact.get(key))[:180]
                    for key in (
                        "artifact_family", "kind", "type", "artifact_type", "output_type",
                        "title", "label", "summary", "description", "filename", "name",
                        "renderer", "representation", "language", "url", "ref",
                    )
                    if _text(artifact.get(key))
                ]
                if artifact_message_id:
                    facts.append("source_message_id=" + artifact_message_id[:100])
                fact_line = "; ".join(facts)
                fact_key = fact_line.casefold()
                if facts and fact_key not in seen_artifact_facts:
                    seen_artifact_facts.add(fact_key)
                    artifact_facts.append(fact_line)
                if len(artifact_facts) >= 12:
                    break
            clean["visual_context"]["latest_assistant_anchor_message_id"] = _text(latest_anchor.get("message_id"))[:120]
            clean["visual_context"]["latest_assistant_answer"] = latest_answer_text[:1800]
            clean["visual_context"]["latest_assistant_artifacts"] = artifact_facts[:8]
            clean["visual_context"]["visual_continuation_source"] = "latest_assistant_message_and_its_artifacts"
            # Do not rebuild or replace OpenAI's plan with a stale thread title.
            # The generator receives the current instruction plus the latest reply
            # and artifact facts as grounding, while the structured plan stays intact.
            grounding = ""
            if latest_answer_text or artifact_facts:
                grounding = (
                    "Verified latest April answer: " + latest_answer_text[:1800] + ". "
                    "Artifacts in the latest answer or the exact selected active branch (the artifact may precede a later text-only status reply): "
                    + (" | ".join(artifact_facts) if artifact_facts else "none recorded in the selected branch") + ". "
                    "Current user instruction: " + request_text[:1200] + ". "
                    "When the current instruction refers to a prior result, continue or revise the matching artifact from this selected branch; do not ask the user to upload an artifact that is already present in the selected branch. "
                    "For a request to create a new artifact, create a new one instead of editing an older artifact. "
                    "Do not import an older unrelated topic or branch."
                )
                if active_branch_evidence:
                    grounding += "\nVerified selected active-branch evidence (not a global history search): " + active_branch_evidence
            if grounding:
                clean["visual_context"]["latest_answer_grounding"] = grounding[:6800]
                clean["visual_context"]["active_branch_evidence_source"] = "authenticated_state_manager_selected_pairs"
        # A screenshot-style April navigation illustration must be grounded in the
        # existing screen blueprint. Do not let the image model invent unrelated UI.
        _visual_source = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
        _visual_brief = _visual_source.get("site_navigation_visual_brief") if isinstance(_visual_source.get("site_navigation_visual_brief"), dict) else None
        if not _visual_brief and isinstance(interpretation.get("intent"), dict):
            _nested_visual = interpretation["intent"].get("visual") if isinstance(interpretation["intent"].get("visual"), dict) else {}
            _visual_brief = _nested_visual.get("site_navigation_visual_brief") if isinstance(_nested_visual.get("site_navigation_visual_brief"), dict) else None
        if _visual_brief:
            # The navigation brief is useful only as visual grounding. Pass it
            # through the same sanitizer as every other context field so nested
            # interpreter/control-plane metadata cannot leak into image prompts.
            safe_visual_brief = _sanitize_visual_context_value(_visual_brief)
            if isinstance(safe_visual_brief, dict) and safe_visual_brief:
                clean["visual_context"]["site_navigation_visual_brief"] = safe_visual_brief
        clean.setdefault("flow_id", identity["flow_id"])
        clean.setdefault("turn_id", identity["message_id"])
        clean.setdefault("user_id", identity["user_id"])
        clean.setdefault("conversation_id", identity["conversation_id"])
        clean.setdefault("dialogue_sequence_id", identity["dialog_id"])
        dialogue_source = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
        clean.setdefault("dialogue_development", _sanitize_visual_context_value(dialogue_source) or {})
        return clean

    # Ambiguous-but-materially-plausible readings may each need their own image.
    # The first typed visual plan is the primary raster; the remaining plans are
    # generated later as separate images in the same GalleryBlock/SceneContract.
    image_specs = raw.get("image_specs") if isinstance(raw.get("image_specs"), list) else []
    if image_specs and isinstance(image_specs[0], dict):
        result = _canonicalize(image_specs[0], raw_plan=raw)
        if result:
            return result

    # Canonical form requested by the Provider contract.
    artifacts = raw.get("artifacts")
    if isinstance(artifacts, list):
        for item in artifacts:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or item.get("artifact_type") or "").strip().lower() not in {"image", "generated_image"}:
                continue
            for candidate in (item.get("spec"), item.get("render_spec"), item.get("payload"), item.get("data"), item):
                result = _canonicalize(candidate, raw_plan=raw)
                if result:
                    return result

    # Compatibility: an image render block may carry the visual plan instead of
    # duplicating it under artifacts[].spec. Do not treat a source URL alone as a
    # prompt; the exact current request is used only by the final safe fallback.
    blocks = raw.get("render_blocks")
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or block.get("artifact_type") or "").strip().lower() not in {"image", "gallery"}:
                continue
            payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
            for candidate in (payload.get("spec"), payload.get("render_spec"), payload, block):
                result = _canonicalize(candidate, raw_plan=raw)
                if result:
                    return result

    direct = raw.get("image_spec")
    if isinstance(direct, dict):
        result = _canonicalize(direct, raw_plan=raw)
        if result:
            return result

    # Some model responses correctly describe the scene but omit the wrapper.
    # Only named image-prompt fields qualify; never use answer/content/summary.
    direct_prompt = _first_prompt(raw, allow_description=False)
    if direct_prompt and request_text:
        return _canonicalize({
            "prompt": direct_prompt,
            "openai_structured_visual_plan_semantic": direct_prompt,
        }, raw_plan=raw)

    # Safe fallback: the explicit user request remains the semantic authority.
    if not request_text:
        return None
    return _canonicalize({
        "prompt": request_text,
        "openai_structured_visual_plan_semantic": request_text,
    }, raw_plan=raw)


async def _generate_image_artifact(
    interpretation: dict[str, Any],
    raw: dict[str, Any],
    identity: dict[str, str],
    *,
    spec_override: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    spec = dict(spec_override) if isinstance(spec_override, dict) else _build_image_spec(raw, interpretation, identity)
    if spec is None:
        return None

    # Add the selected IT ROOM screen map to the generation prompt only when the
    # current Interpretation explicitly authorized a Premium UI reconstruction.
    # The local screenshot bytes/path are never attached or forwarded as output.
    intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    visual = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
    ui_map = visual.get("premium_ui_visual_reconstruction") if isinstance(visual.get("premium_ui_visual_reconstruction"), dict) else {}
    if (
        bool(intent.get("ui_visual_reconstruction_request"))
        and _text(intent.get("ui_visualization_mode") or visual.get("ui_visualization_mode")).lower() == "image"
        and ui_map
    ):
        screen_rows = ui_map.get("screens") if isinstance(ui_map.get("screens"), list) else []
        screen_briefs: list[str] = []
        for screen in screen_rows[:2]:
            if not isinstance(screen, dict):
                continue
            parts = [
                _text(screen.get("screen_title") or screen.get("title") or screen.get("id")),
                "route=" + _text(screen.get("route")),
                "appearance=" + _text(screen.get("appearance")),
            ]
            viewport = screen.get("viewport") if isinstance(screen.get("viewport"), dict) else {}
            if viewport:
                parts.append("viewport=" + _text(viewport.get("orientation") or "portrait") + ", long mobile page")
            landmarks = screen.get("landmarks") if isinstance(screen.get("landmarks"), list) else []
            for landmark in landmarks[:12]:
                if not isinstance(landmark, dict):
                    continue
                parts.append(
                    "landmark: " + _text(landmark.get("where")) + " | label: "
                    + _text(landmark.get("label")) + " | purpose: " + _text(landmark.get("purpose"))
                )
            screen_briefs.append("\n".join(part for part in parts if part and not part.endswith("=")))
        controls = ui_map.get("verified_controls") if isinstance(ui_map.get("verified_controls"), list) else []
        control_lines = [
            "control: " + _text(row.get("label")) + " | " + _text(row.get("where")) + " | " + _text(row.get("purpose"))
            for row in controls[:10] if isinstance(row, dict)
        ]
        reconstruction_prompt = (
            "\n\nSOURCE-GROUNDED APRIL UI RECONSTRUCTION (ILLUSTRATIVE, NOT A REAL SCREENSHOT):\n"
            "Reconstruct a close, coherent mobile interface mockup from these verified internal layout records. "
            "Preserve the page hierarchy, relative vertical order, card grouping, alignment, spacing, dark palette, "
            "labels and control relationships. Make the relevant target card/control visually clear. Do not invent "
            "buttons, routes, features, numbers, account IDs, balances, prices, timestamps or user-specific state. "
            "Use neutral placeholders for dynamic/private values. Keep the result clearly an illustrative reconstruction; "
            "never claim it is a captured/live April screenshot. Do not add arrows or annotations unless the current "
            "request explicitly asks for them.\n"
            + "\n\n".join(screen_briefs)
            + ("\nVERIFIED CONTROLS:\n" + "\n".join(control_lines) if control_lines else "")
            + "\nVISUAL LANGUAGE: " + _text(ui_map.get("global_visual_language"))[:900]
        )
        base_prompt = _text(spec.get("openai_structured_visual_plan_semantic") or spec.get("prompt"))
        combined_prompt = (base_prompt + reconstruction_prompt).strip()
        spec["prompt"] = combined_prompt
        spec["openai_structured_visual_plan_semantic"] = combined_prompt
        spec["visual_generation_prompt"] = combined_prompt
        spec["ui_visual_reference_role"] = "internal_it_room_map_only"
        spec["ui_visualization_mode"] = "illustrative_reconstruction"
        _apr_timing_log(
            "premium_ui_visual_reference_applied", None,
            screen_count=len(screen_briefs), control_count=len(control_lines),
            source_assets_attached=False, renderer="C_APRIL_IMAGES_GENERATOR",
        )

    from blocks.C_APRIL_IMAGES_GENERATOR import generate_from_spec

    return await generate_from_spec(spec, variant="processor_route")


async def _edit_image_artifact(
    interpretation: dict[str, Any],
    visual_context: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Edit the selected source image through the existing GPT Image edit route."""
    intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    # A requested source upload often arrives with a short acknowledgement
    # ("Вот", "Добавляй", "Прикрепил"). In that case the actual edit operation
    # is the still-pending instruction recovered from the authenticated prior pair.
    request_text = _text(intent.get("image_edit_instruction"))
    if not request_text:
        request_text = _text(input_data.get("original_request") or input_data.get("normalized_request"))
    if not request_text:
        return None
    selected = _select_image_edit_source(visual_context or [], request_text=request_text)
    if not selected:
        return None
    source_bytes, source_mime, source_item = selected
    edit_prompt_parts = [
        "Edit the supplied source image according to this exact user edit instruction: " + request_text + ".",
        "STRICT EDIT SCOPE: make only the changes explicitly requested in this current instruction. Preserve every unaffected pixel and detail, including composition, background, perspective, lighting, layout, existing text, and controls.",
        "Do not add any unrequested element: no arrows, pointers, red markers, labels, circles, highlights, callouts, captions, icons, decorative accents, explanatory annotations, or extra UI. Do not add a marker merely to indicate which text or number was changed.",
        "Treat constraints such as 'without the red arrow', 'remove the pointer', 'do not add a marker', and equivalent wording as strict prohibitions. If a prohibited element is already present in the supplied source, remove only that element and preserve the requested edits.",
        "Only if the current user instruction expressly asks to indicate, point to, highlight, circle, or show where to press may you add the minimum necessary visual marker. Follow the user's stated marker type, colour, and target; do not infer this permission from an unrelated edit.",
        "When a colour is explicitly requested for an allowed change, match that colour accurately. Otherwise do not introduce a new colour accent or annotation.",
        "Do not replace the source with a new scene, redraw unrelated UI, add people/decorations, change unrelated numbers, or invent controls. The current user's instruction is authoritative; prior turns may identify the source image but do not authorize extra modifications.",
    ]
    visual_context_data = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
    ui_brief = visual_context_data.get("site_navigation_visual_brief") if isinstance(visual_context_data.get("site_navigation_visual_brief"), dict) else {}
    if ui_brief:
        try:
            import json as _json
            compact_ui_brief = _json.dumps(ui_brief, ensure_ascii=False, separators=(",", ":"))[:2600]
            edit_prompt_parts.append("Verified April interface context (use only to identify a control explicitly named by the user; it does not authorize adding arrows, labels, or other overlays): " + compact_ui_brief)
        except Exception:
            pass
    edit_prompt = " ".join(edit_prompt_parts)
    from blocks.C_APRIL_IMAGES_GENERATOR import edit_image_result
    result = await edit_image_result(source_bytes, edit_prompt, quality="low")
    if not isinstance(result, dict) or not result.get("success") or not result.get("image_bytes"):
        return None
    result["operation"] = "edit"
    result["source_asset_message_id"] = _text(source_item.get("asset_message_id"))
    result["source_asset_role"] = _text(source_item.get("asset_role") or "user_input")
    result["source_asset_filename"] = _text(source_item.get("filename"))[:200]
    result["source_asset_mime_type"] = source_mime
    return result


def _latest_answer_offers_image(dialogue_context: dict[str, Any]) -> bool:
    """Check whether the authenticated latest assistant answer explicitly offered an image."""
    context = dialogue_context if isinstance(dialogue_context, dict) else {}
    relation = context.get("latest_answer_relation") if isinstance(context.get("latest_answer_relation"), dict) else {}
    # State Manager can identify a reply to April's invitation even when the
    # older `expects_user_input` summary flag is false. Preserve that semantic
    # evidence instead of requiring both fields to agree.
    if not (bool(relation.get("expects_user_input")) or bool(relation.get("answer_invitation_reply"))):
        return False
    anchor = context.get("latest_assistant_anchor") if isinstance(context.get("latest_assistant_anchor"), dict) else {}
    if not anchor:
        anchor = context.get("anchor") if isinstance(context.get("anchor"), dict) else {}
    answer = _text(
        anchor.get("assistant_last_message") or anchor.get("assistant_message")
        or anchor.get("april") or relation.get("answer_excerpt")
    )[:5200].lower().replace("ё", "е")
    has_image_subject = bool(re.search(
        r"(?:фото\w*|фотограф\w*|фотк\w*|картинк\w*|изображен\w*|снимк\w*|\bimage\b|\bphoto\b|\bpicture\b)",
        answer, re.IGNORECASE,
    ))
    offers_delivery = bool(re.search(
        r"(?:могу\s+(?:показать|прислать|создать|сделать|подготовить)|"
        r"(?:показать|прислать|создать)\s+(?:его|ее|ее\s+же|это|такое)?\s*(?:фото|картинк|изображен)|"
        r"would\s+you\s+like.{0,60}(?:photo|picture|image)|"
        r"i\s+can\s+(?:show|send|create|make).{0,60}(?:photo|picture|image))",
        answer, re.IGNORECASE | re.DOTALL,
    ))
    return bool(has_image_subject and offers_delivery)


def _select_restored_output_image(
    restored_assets: list[dict[str, Any]],
    current_request: str,
    dialogue_context: dict[str, Any],
) -> dict[str, Any] | None:
    """Select the most relevant generated image inside the already-selected branch.

    Uses the asset's own saved prompt/caption and authenticated branch metadata.
    It never searches outside `restored_assets` or picks a user-uploaded image.
    """
    candidates = [
        item for item in (restored_assets or [])
        if isinstance(item, dict)
        and _text(item.get("kind")).lower() == "image"
        and _text(item.get("asset_role")).lower() in {"april_output", "assistant_output", "generated"}
        and _text(item.get("_content_data_uri")).startswith("data:image/")
    ]
    if not candidates:
        return None
    query_subjects = _subject_tokens(current_request)
    ranked: list[tuple[float, int, int, dict[str, Any]]] = []
    for position, item in enumerate(candidates):
        evidence = " ".join(
            _text(item.get(key))
            for key in ("prompt", "caption", "alt", "analysis_summary", "filename", "output_type")
        )
        details = item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else []
        evidence += " " + " ".join(_text(value) for value in details)
        score = _subject_overlap(query_subjects, _subject_tokens(evidence)) if query_subjects else 0.0
        message_id = _text(item.get("asset_message_id"))
        timestamp_match = re.search(r"(?:msg_)?(\d{10,})", message_id)
        timestamp = int(timestamp_match.group(1)) if timestamp_match else 0
        try:
            sequence_index = int(item.get("sequence_index") or 0)
        except (TypeError, ValueError, OverflowError):
            sequence_index = 0
        ranked.append((score, timestamp, sequence_index * 1000 + position, item))
    # Semantic subject alignment outranks recency. If the user's short reply has
    # no recoverable subject, recency remains the tie-break inside this branch.
    ranked.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    best = ranked[0]
    if query_subjects and best[0] <= 0:
        # Do not substitute a visibly unrelated image when the named subject
        # cannot be grounded in any restored asset in this branch.
        return None
    return best[3]


def _image_status_language(interpretation: dict[str, Any]) -> str:
    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    language = _text(input_data.get("display_language") or "").lower()
    return "uk" if language in {"uk", "ua", "uk-ua"} else "en" if language in {"en", "en-us", "en-gb"} else "ru"


def _remove_stale_image_operation_sentences(text: Any) -> str:
    """Remove only source-upload/capability sentences contradicted by the actual operation."""
    value = _text(text)
    if not value:
        return ""
    kept_paragraphs: list[str] = []
    for paragraph in re.split(r"\n\s*\n", value):
        if not paragraph.strip():
            continue
        # Preserve headings, bullets, URLs and code as units; split prose only at
        # sentence boundaries so a stale upload request cannot erase a whole section.
        if paragraph.lstrip().startswith(("#", "- ", "* ", "> ", "```")):
            if _is_missing_source_reply(paragraph) or _is_generic_image_capability_reply(paragraph):
                cleaned = re.sub(
                    r"(?is)(?:прикрепи(?:те)?|загрузите|пришлите|добавьте)\b.{0,120}(?:исходн\w*|фото|картинк\w*|изображени\w*|снимок)[^.!?]*[.!?]?|"
                    r"(?:не могу|не умею|не способен).{0,160}(?:созда\w*|сгенерир\w*|прикреп\w*).{0,120}(?:изображени\w*|картинк\w*|фото)[^.!?]*[.!?]?",
                    "", paragraph,
                ).strip()
                if cleaned:
                    kept_paragraphs.append(cleaned)
            else:
                kept_paragraphs.append(paragraph.strip())
            continue
        sentences = re.split(r"(?<=[.!?])\s+(?=[А-ЯЁA-Z0-9«])", paragraph.strip())
        kept_sentences = [
            sentence.strip() for sentence in sentences
            if sentence.strip()
            and not _is_missing_source_reply(sentence)
            and not _is_generic_image_capability_reply(sentence)
        ]
        # If the whole paragraph was one compound source-request sentence, discard
        # only that paragraph; independent preceding/following paragraphs survive.
        if kept_sentences:
            kept_paragraphs.append(" ".join(kept_sentences))
    return "\n\n".join(kept_paragraphs).strip()


def _is_substantive_answer_for_image(text: Any) -> bool:
    value = _remove_stale_image_operation_sentences(text)
    if len(value) < 35:
        return False
    if re.fullmatch(
        r"(?is)(?:извин\w*[.! ]*)?(?:не\s+удалось\s+(?:создать|обработать|изменить)|"
        r"предыдущ\w*\s+попытк\w*\s+не\s+удал\w*|"
        r"готово\s*[—-]?\s*(?:изображени\w*\s+создано|картинк\w*\s+готов\w*))[^.!?]{0,100}[.!]?",
        value,
    ):
        return False
    return True


def _merge_image_status(answer: Any, status: str, *, operation_succeeded: bool = True) -> str:
    """Preserve substantive answer text and append a factual artifact status."""
    source = _remove_stale_image_operation_sentences(answer)
    if not operation_succeeded and source:
        source = re.sub(
            r"(?is)(?:изображени\w*|фото\w*|картинк\w*).{0,70}(?:создано|готово|сгенерирован\w*|успешно\s+(?:создан|сохранен)|ready|created|generated)[^.!?]*[.!?]?",
            "", source,
        ).strip()
    status = _text(status)
    if not status:
        return source
    if not _is_substantive_answer_for_image(source):
        return status
    normalized_source = source.lower().replace("ё", "е")
    normalized_status = status.lower().replace("ё", "е")
    if normalized_status in normalized_source:
        return source
    if re.search(
        r"(?:изображени\w*\s+(?:создано|готово|восстановлено|отредактировано)|"
        r"фото\w*\s+(?:готово|создано|восстановлено)|"
        r"image\s+(?:created|ready|restored|edited))",
        normalized_source, re.IGNORECASE,
    ):
        return source
    return source.rstrip() + "\n\n" + status


def _sync_packaged_answer(packaged: dict[str, Any], answer: str, summary: str = "") -> None:
    """Synchronize canonical text aliases without flattening the SceneContract."""
    packaged["answer"] = answer
    packaged["content"] = answer
    packaged["summary"] = summary or answer[:180]
    blocks = packaged.get("render_blocks") if isinstance(packaged.get("render_blocks"), list) else []
    text_blocks = [
        block for block in blocks
        if isinstance(block, dict)
        and _text(block.get("type") or block.get("artifact_type")).lower()
        in {"text", "message", "answer", "markdown", "message_text"}
    ]
    if not text_blocks:
        blocks.insert(0, {
            "type": "text",
            "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
            "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
            "content": answer,
            "text": answer,
        })
    elif len(text_blocks) == 1:
        # A single text block represents the full narrative; keep it identical to
        # the canonical answer. When multiple text fragments interleave renderers,
        # retain their original boundaries and anchors instead of flattening them.
        text_blocks[0]["content"] = answer
        text_blocks[0]["text"] = answer
        if "markdown" in text_blocks[0]:
            text_blocks[0]["markdown"] = answer
    packaged["render_blocks"] = blocks


def _image_edit_message(interpretation: dict[str, Any], state: str) -> str:
    """Use a truthful, stable message for edit lifecycle states, in the user's language."""
    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    language = _text(input_data.get("display_language") or "").lower()
    request = _text(input_data.get("original_request") or input_data.get("normalized_request")).lower().replace("ё", "е")
    if language in {"uk", "ua", "uk-ua"}:
        if state == "missing_source":
            return "Щоб змінити саме твою фотографію, прикріпи вихідне зображення. Зараз його немає, тому я не створюватиму окрему картинку замість редагування."
        if state == "processing":
            return "Обробляю вихідне зображення та вношу лише запитану зміну."
        if state == "success":
            if "галоч" in request:
                return "Готово — додала зелену позначку до вихідного зображення. Нижче — відредагований результат."
            return "Готово — внесла запитану зміну у вихідне зображення. Нижче — результат."
        return "Не вдалося обробити зображення цього разу. Вихідне зображення не змінене; спробуй повторити запит."
    if language in {"en", "en-us", "en-gb"}:
        if state == "missing_source":
            return "Please attach the original photo so I can edit that image. It is not available in this turn, so I will not generate a separate picture as a substitute."
        if state == "processing":
            return "I’m editing the source image and applying only the requested change."
        if state == "success":
            if "галоч" in request or "check mark" in request or "tick" in request:
                return "Done — I added the green check mark to the source image. The edited result is below."
            return "Done — I applied the requested change to the source image. The edited result is below."
        return "I couldn’t process the image this time. The source image was not changed; please try again."
    # Russian is the default for auto-language requests written in Cyrillic.
    if state == "missing_source":
        return "Чтобы изменить именно твою фотографию, прикрепи исходное изображение. Сейчас его нет, поэтому я не буду создавать отдельную картинку вместо редактирования."
    if state == "processing":
        return "Обрабатываю исходное изображение и вношу только запрошенное изменение."
    if state == "success":
        if "галоч" in request:
            return "Готово — добавила зелёную галочку на исходное изображение. Ниже — результат редактирования."
        if "хаски" in request or "собак" in request:
            return "Готово — добавила хаски на исходную фотографию. Ниже — результат редактирования."
        return "Готово — внесла запрошенное изменение в исходное изображение. Ниже — результат редактирования."
    return "Не удалось обработать изображение в этот раз. Исходное изображение не изменено; попробуй повторить запрос."


def _build_scene(
    response: MachineResponse,
    identity: dict[str, str],
    interpretation: dict[str, Any],
    turn_index: int,
    route_meta: dict[str, Any],
) -> dict[str, Any]:
    scene = MachineScene(
        scene_id=_stable_scene_id(identity),
        turn_id=identity["message_id"],
        flow_id=identity["flow_id"],
        topic_group=_text(
            (interpretation.get("dialogue") or {}).get("continuation_context", {}).get("active_topic")
        ),
        continuation=(
            _text((interpretation.get("dialogue") or {}).get("relation")).upper()
            == "CONTINUE"
        ),
        user_id=identity["user_id"],
        conversation_id=identity["conversation_id"],
        dialogue_sequence_id=identity["dialog_id"],
        sequence_turn_index=turn_index,
        active_task=dict((interpretation.get("intent") or {})),
        dialogue_state=dict((interpretation.get("dialogue") or {})),
        dialogue_development={
            "interpretation_id": identity["interpretation_id"],
            "memory_search_engine": "state_manager_topic_section_search_v10_active_branch_repair_evidence",
        },
        result_event={
            "status": "complete",
            "provider_calls": 0 if bool((response.metadata or {}).get("local_clarification")) else 1 + int((response.metadata or {}).get("provider_retries", 0)),
            "provider_retries": int((response.metadata or {}).get("provider_retries", 0)),
            "provider_output_limit": str((response.metadata or {}).get("provider_output_limit") or 12000),
            "canonical_route": CANONICAL_ROUTE,
        },
        blocks=list(response.render_blocks or []),
        metadata={
            **dict(response.metadata or {}),
            "identity": identity,
            "canonical_route": CANONICAL_ROUTE,
            "route": route_meta,
        },
    )
    contract = build_scene_contract(scene)
    contract.authenticated_scope = {
        "user_id": identity["user_id"],
        "conversation_id": identity["conversation_id"],
        "dialogue_sequence_id": identity["dialog_id"],
    }
    # The persisted scene is the final answer, not the earlier provisional
    # stream event. Record terminal lifecycle flags with the durable SceneContract.
    contract_payload = contract.__dict__
    contract_payload["status"] = "complete"
    contract_payload["render_status"] = "complete"
    contract_payload["partial"] = False
    contract_payload["image_pending"] = False
    contract_result_event = contract_payload.get("result_event")
    if isinstance(contract_result_event, dict):
        contract_result_event["status"] = "complete"
    return {
        "answer": response.answer,
        "content": response.content or response.answer,
        "summary": response.summary,
        "render_blocks": contract.render_blocks,
        "scene_contract": contract_payload,
        "artifacts": list(response.artifacts or []),
    }


def _mime_data_uri(raw: bytes, mime_type: str) -> str:
    import base64
    return f"data:{mime_type or 'application/octet-stream'};base64," + base64.b64encode(raw).decode("ascii")


def _decode_saved_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _looks_like_image_edit_request(value: Any) -> bool:
    text = _text(value)
    return bool(_detect_image_modification(text) or _detect_contextual_image_edit(text))


def _looks_like_referential_image_edit(value: Any) -> bool:
    """Infer an image revision from the edit target and conversational context."""
    low = _text(value).lower().replace("ё", "е")
    explicit_visual_revision = bool(
        re.search(r"\b(?:передел\w*|исправ\w*|поправ\w*|перерис\w*|замени\w*|сделай\s+иначе|я\s+(?:же\s+)?просил\w*|я\s+(?:же\s+)?просила\w*|не\s+так|wrong|redo|revise|i\s+asked|change\s+it)\b", low, re.I)
        and re.search(r"(?:стрелк\w*|указател\w*|pointer|arrow|цвет\w*|красн\w*|зелен\w*|red|green|кнопк\w*|подсвет\w*|выдел\w*|куда\s+нажать|highlight|marker)", low, re.I)
    )
    if explicit_visual_revision:
        return True
    if not _looks_like_image_edit_request(low):
        return False
    return bool(re.search(
        r"(?:\b(?:на|в|по|с|к)\s+(?:этом|этой|этих|этот|эта|эти)\s+(?:фото\w*|фотк\w*|фотограф\w*|картинк\w*|"
        r"изображени\w*|иллюстрац\w*|рисунк\w*|снимк\w*|канистр\w*|этикетк\w*)|"
        r"\bк\s+(?:этой|той|такой)\s+иллюстрац\w*|"
        r"\b(?:ту|эту|предыдущую|прошлую)\s+(?:фото\b|фотограф\w*|фотк\w*|снимк\w*|иллюстрац\w*|картинк\w*|изображени\w*)\b|"
        r"\bпро\s+(?:то\s+)?(?:фото\b|фотограф\w*|фотк\w*)\b|"
        r"\b(?:на|в)\s+(?:ней|нее|неё|нем|нём|н[её]м|них|этом|этой)\b|"
        r"\b(?:this|that)\s+(?:photo|image|picture|illustration|drawing|canister|label)\b|\b(?:on it|in it|on this one)\b)",
        low, re.IGNORECASE,
    ))


def _decode_image_source_item(item: dict[str, Any]) -> tuple[bytes, str] | None:
    """Decode image bytes from a current or restored visual-context item."""
    for key in ("image_url", "data_uri", "src", "image_data_uri"):
        value = item.get(key)
        if isinstance(value, str) and value.startswith("data:image/"):
            decoded = _decode_asset_data_uri(value)
            if decoded and decoded[0]:
                return decoded
    return None


def _image_source_subject_terms(value: Any) -> list[str]:
    """Return a cautious hint for the source scene, excluding requested additions.

    In "добавь к этой фотке пустыни караван с верблюдами", the source hint is
    "пустыни"; later nouns describe what should be added. When the phrase only says
    "добавь к этой фотке караван", it returns no hint and the active-dialog latest
    image is preferred over unrelated historical artifacts.
    """
    low = _text(value).lower().replace("ё", "е")
    image_match = re.search(
        r"(?:фотограф\w*|фотк\w*|фото\b|картинк\w*|изображен\w*|снимк\w*|"
        r"\bimage\b|\bphoto\b|\bpicture\b|\billustration\b)", low, re.I,
    )
    if not image_match:
        return []
    tail = low[image_match.end():image_match.end() + 120]
    tail = re.split(r"[.!?;\n]", tail, maxsplit=1)[0]
    # The edit verb can precede the image noun ("добавь ему на фотку ..."),
    # so inspect the complete current instruction rather than only its tail.
    edit_after_source = bool(re.search(
        r"\b(?:добав\w*|дорис\w*|измени\w*|отредактир\w*|замени\w*|удали\w*|убери\w*|"
        r"передел\w*|исправ\w*|add\w*|edit\w*|change\w*|modify\w*)\b", low, re.I,
    ))
    # In edit requests, a clause introduced by "именно/specifically" names the
    # source subject after the requested addition (e.g. "красные усы именно
    # Менделееву"). Use that subject, not the color/object being added.
    if edit_after_source:
        named_source = re.search(r"(?:\bименно\b|\bspecifically\b|\bexactly\b)\s+([a-zа-яёіїєґ][a-zа-яёіїєґ-]{2,})", tail, re.I)
        if named_source:
            return [named_source.group(1)[:5]]
    raw_words = re.findall(r"[a-zа-яёіїєґ][a-zа-яёіїєґ-]{1,}", tail, re.I)
    skip = {
        "с", "со", "из", "изо", "на", "в", "во", "про", "об", "обо", "о", "от", "для",
        "with", "of", "from", "about", "in", "on", "the", "a", "an", "this", "that",
        "эту", "этой", "этот", "эта", "эти", "ту", "той", "тот", "которую", "который",
        "которое", "ты", "мне", "моя", "мою", "твою", "твоя", "твой", "твоем", "твоей",
        "добавь", "добавить", "дорисуй", "дорисовать", "измени", "изменить", "отредактируй",
        "замени", "удали", "убери", "переделай", "переделать", "перерисуй", "исправь", "исправить",
        "сохрани", "какую", "цифрами", "цифры", "цифру", "цифр", "числа", "число", "показание",
        "показания", "дисплей", "дисплея", "дисплее", "стрелка", "стрелки", "стрелку", "стрелкой",
        "указатель", "указателя", "указателем", "маркер", "маркера", "красный", "красная", "красной",
        "красную", "красные", "красных", "красным", "усы", "усов", "усами", "именно", "без", "не", "лишний", "лишняя", "лишней", "да", "но", "только", "выдай", "пришли",
    }
    words = [word for word in raw_words if word not in skip and len(word) >= 3]
    if not words:
        return []
    # A bare image-object request has already been parsed as noun + concrete
    # subject. Its single subject token is sufficient to choose among multiple
    # images in the selected branch (e.g. "фото Николы" versus "фото Маска").
    if _bare_image_object_request(value):
        return [words[0][:12]]
    explicit_link = bool(re.match(r"\s*(?:с\b|со\b|из\b|про\b|of\b|with\b|from\b|about\b)", tail, re.I))
    if not (explicit_link or len(words) >= 2 or edit_after_source):
        return []
    # Keep just the first source-scene token; never score all later add-on nouns.
    return [words[0][:12]]



_ARTIFACT_FAMILY_ALIASES = {
    "table_data": "table", "chart": "graph", "plot": "graph", "svg": "diagram",
    "flowchart": "diagram", "mermaid": "diagram", "equation": "formula", "math": "formula",
    "latex": "formula", "source_code": "code", "hyperlink": "link", "links": "link",
    "url": "link", "image_gallery": "image", "generated_image": "image", "image_edit": "image",
    "gallery": "image", "photo": "image", "picture": "image", "copy_block": "copy",
}


def _artifact_family(value: Any) -> str:
    raw = _text(value).strip().lower().replace("-", "_").replace(" ", "_")
    return _ARTIFACT_FAMILY_ALIASES.get(raw, raw)


def _artifact_block_payload(block: dict[str, Any]) -> dict[str, Any]:
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
    if payload:
        return payload
    data = block.get("data") if isinstance(block.get("data"), dict) else {}
    if data:
        return data
    return block


def _artifact_block_is_concrete(block: Any, family: str) -> bool:
    if not isinstance(block, dict):
        return False
    family = _artifact_family(family or block.get("type") or block.get("artifact_type") or block.get("kind"))
    payload = _artifact_block_payload(block)
    if family == "diagram":
        svg = _text(payload.get("svg") or payload.get("source_svg") or payload.get("svg_payload"))
        # An <svg> wrapper alone is not a diagram. Require actual drawable geometry
        # or labels so a repaired empty shell cannot be selected as a completed source.
        if len(svg) > 80 and re.search(r"<(?:path|rect|circle|ellipse|polygon|polyline|line|text|image|use)\b", svg, re.I):
            return True
        for key in ("elements", "shapes", "nodes", "edges", "geometry", "primitives"):
            value = payload.get(key)
            if isinstance(value, (list, dict)) and bool(value):
                return True
        mermaid = _text(payload.get("mermaid") or payload.get("source") or payload.get("diagram_source"))
        if mermaid:
            declared = re.findall(r"(?m)^\s*[A-Za-z][A-Za-z0-9_-]*\s*(?:\[[^]]+\]|\([^)]*\)|\{[^}]+\})", mermaid)
            if len(declared) >= 2 or re.search(r"<svg|<path|<line|<rect|<circle", mermaid, re.I):
                return True
        return False
    if family == "graph":
        for key in ("series", "datasets", "traces", "points", "data", "values"):
            value = payload.get(key)
            if isinstance(value, (list, dict)) and len(value) >= 1:
                return True
        return False
    if family == "table":
        headers = payload.get("headers") or payload.get("columns")
        rows = payload.get("rows") or payload.get("data")
        return isinstance(headers, list) and bool(headers) and isinstance(rows, list) and bool(rows)
    if family == "formula":
        return any(_text(payload.get(key)) for key in ("latex", "formula", "equation", "expression", "math"))
    if family == "code":
        return any(len(_text(payload.get(key))) > 8 for key in ("code", "source_code", "content", "text"))
    if family == "link":
        return bool(re.match(r"https?://", _text(payload.get("url") or payload.get("href") or payload.get("uri")))) or bool(payload.get("links"))
    if family == "copy":
        return any(_text(payload.get(key)) for key in ("content", "text", "code"))
    if family == "image":
        if _decode_image_source_item(payload):
            return True
        if any(payload.get(key) not in (None, "", [], {}) for key in ("asset_ref", "asset_id", "image_base64", "image_data_uri", "src", "url")):
            return True
        return _artifact_family(block.get("type") or block.get("artifact_type")) == "image"
    if family in {"file", "audio", "video"}:
        return any(payload.get(key) not in (None, "", [], {}) for key in ("asset_ref", "asset_id", "filename", "url", "src", "content"))
    return False


def _selected_branch_artifact_target(dialogue_context: dict[str, Any], current_request: str) -> dict[str, Any]:
    """Resolve a revision/recovery target from the exact branch State Manager selected.

    The latest USER↔APRIL exchange is inspected first. Only then are compatible
    selected pairs consulted. Candidate rows outside selected_pairs are never
    admitted merely because they share a chat/dialog ID.
    """
    selected = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
    anchor = dialogue_context.get("anchor") if isinstance(dialogue_context.get("anchor"), dict) else {}
    # State Manager returns the authenticated latest exchange separately from the
    # selected historical source. Keep it for the pending-output audit: a saved
    # source diagram alone cannot tell us that the immediately preceding edit
    # attempt returned the wrong family (for example, an Einstein portrait).
    latest_exchange = (
        dialogue_context.get("latest_assistant_anchor")
        if isinstance(dialogue_context.get("latest_assistant_anchor"), dict) else {}
    )
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in [*selected, anchor, latest_exchange]:
        if not isinstance(row, dict):
            continue
        message_id = _text(row.get("message_id") or row.get("source_message_id"))
        if not message_id or message_id in seen:
            continue
        seen.add(message_id)
        rows.append(row)
    if not rows:
        return {}

    def _stamp(row: dict[str, Any]) -> float:
        try:
            return float(row.get("created_at") or row.get("timestamp") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0

    rows.sort(key=_stamp)
    latest_id = _text(latest_exchange.get("message_id"))
    latest = next((row for row in rows if latest_id and _text(row.get("message_id")) == latest_id), rows[-1])
    low = _text(current_request).lower().replace("ё", "е")
    if not low:
        return {}

    mutation = bool(re.search(
        r"(?:измен\w*|помен\w*|повер\w*|развер\w*|перевер\w*|ориентир\w*|передел\w*|исправ\w*|поправ\w*|"
        r"доработ\w*|обнов\w*|добав\w*|убер\w*|удал\w*|замен\w*|редактир\w*|перестро\w*|"
        r"revise\w*|edit\w*|change\w*|rotate\w*|flip\w*|turn\w*|correct\w*|fix\w*|update\w*|add\w*|remove\w*|replace\w*)",
        low, re.IGNORECASE,
    ))
    status_or_wait = bool(re.search(
        r"(?:^\s*(?:где|куда|когда|ну\s+и\s+где|покажи\s+результат|пришло\s+ли|готово\s+ли)\b|"
        r"\b(?:жду|ожидаю|где\s+(?:результат|файл|изображение|схема)|куда\s+(?:пришло|отправил))\b|"
        r"\b(?:where|when)\s+(?:is|did|was)\b|\bstill\s+waiting\b)", low, re.IGNORECASE,
    ))
    # A genuinely new output request must not accidentally edit an older artifact.
    explicit_fresh = bool(re.search(
        r"(?:с\s+нуля|заново\s+создай|создай\s+нов\w*|нарисуй\s+нов\w*|построй\s+нов\w*|"
        r"from\s+scratch|create\s+a\s+new|draw\s+a\s+new|generate\s+a\s+new)", low, re.IGNORECASE
    ))

    latest_user = _text(latest.get("user") or latest.get("user_text"))
    latest_answer = _text(latest.get("assistant_last_message") or latest.get("april") or latest.get("april_text"))
    affirmative_reply = bool(re.match(
        r"^\s*(?:да|ага|угу|ок(?:ей)?|хорошо|конечно|верно|точно|yes|yeah|yep|sure|okay|ok)\b",
        low, re.IGNORECASE,
    ))
    latest_answer_offers_action = bool(
        re.search(r"(?:\b(?:хочешь|хотите|могу|можем|предлагаю|нужно\s+ли|можно\s+я|would\s+you\s+like|shall\s+i|want\s+me\s+to|can\s+i)\b)", latest_answer, re.I)
        and re.search(r"(?:повер\w*|развер\w*|перевер\w*|измен\w*|исправ\w*|добав\w*|убер\w*|замен\w*|редактир\w*|перестро\w*|показ\w*|выдать|пришл\w*|rotate|flip|change|fix|edit|add|remove|replace|show|send)", latest_answer, re.I)
    )
    affirmative_action = bool(affirmative_reply and latest_answer_offers_action)
    corrective_feedback = bool(
        re.search(r"(?:я\s+просил\w*|я\s+просила|не\s+так|не\s+то|не\s+тот|не\s+та|неверн\w*|ошиб\w*|wrong|not\s+what\s+i\s+asked|i\s+asked)", low, re.I)
        and re.search(r"(?:вертик\w*|горизонт\w*|повер\w*|развер\w*|перевер\w*|цвет\w*|красн\w*|зелен\w*|размер\w*|положен\w*|располож\w*|форм\w*|вид\w*|rotate|vertical|horizontal|color|size|position)", low, re.I)
    )
    latest_blocks = latest.get("assistant_structured_output") if isinstance(latest.get("assistant_structured_output"), list) else []
    latest_families = {_artifact_family(block.get("type") or block.get("artifact_type") or block.get("kind"))
                       for block in latest_blocks if isinstance(block, dict) and _artifact_block_is_concrete(block, _artifact_family(block.get("type") or block.get("artifact_type") or block.get("kind")))}
    latest_requested_output = bool(re.search(
        r"(?:выдай|пришли|покажи|нарисуй|изобрази|создай|построй|сделай|сформируй|экспортируй|"
        r"send|show|draw|create|build|generate|render|deliver|output)", latest_user, re.IGNORECASE
    ))
    latest_request_mutation = bool(re.search(
        r"(?:измен\w*|помен\w*|повер\w*|развер\w*|перевер\w*|ориентир\w*|передел\w*|"
        r"исправ\w*|поправ\w*|редактир\w*|доработ\w*|обнов\w*|rotate\w*|flip\w*|revise\w*|edit\w*)",
        latest_user, re.IGNORECASE,
    ))
    # A wrong-family result (for example, a raster portrait returned instead of
    # the requested magnet diagram) does not fulfil the requested artifact. Audit
    # the selected same-subject branch before declaring the output complete.
    latest_user_terms = set(_subject_tokens(latest_user))
    missing_same_subject_families: set[str] = set()
    if latest_request_mutation and latest_user_terms:
        for candidate_row in rows:
            candidate_text = " ".join(_text(candidate_row.get(key)) for key in (
                "topic", "user", "user_text", "assistant_last_message", "april", "branch_summary"
            ))
            candidate_terms = set(_subject_tokens(candidate_text))
            if not candidate_terms or _subject_overlap(latest_user_terms, candidate_terms) < 0.50:
                continue
            candidate_blocks = candidate_row.get("assistant_structured_output") if isinstance(candidate_row.get("assistant_structured_output"), list) else []
            for candidate_block in candidate_blocks:
                if not isinstance(candidate_block, dict):
                    continue
                candidate_family = _artifact_family(
                    candidate_block.get("type") or candidate_block.get("artifact_type")
                    or candidate_block.get("kind") or candidate_block.get("renderer")
                )
                if candidate_family in {"diagram", "graph", "table", "formula", "code", "link", "copy", "file"} and _artifact_block_is_concrete(candidate_block, candidate_family):
                    if candidate_family not in latest_families:
                        missing_same_subject_families.add(candidate_family)
    pending_output = bool(
        latest_requested_output and latest_answer
        and (not latest_families or bool(missing_same_subject_families))
    )
    mutation = bool(mutation or affirmative_action or corrective_feedback)
    actionable = mutation or (status_or_wait and pending_output)
    if not actionable or explicit_fresh:
        return {}

    # An affirmative response is meaningful only because the exact previous April
    # answer offered a concrete operation. Use that offer to resolve the artifact
    # subject when the user's reply is simply "да"/"сделай".
    scoring_request = current_request
    if affirmative_action:
        scoring_request = (current_request + " " + latest_answer).strip()
    elif status_or_wait and pending_output:
        # A status question has no subject of its own; score it against the exact
        # user request whose artifact is still missing, not the possibly-wrong
        # latest assistant prose.
        scoring_request = latest_user.strip() or latest_answer
    current_terms = set(_subject_tokens(scoring_request))
    latest_topic_id = _text(latest.get("topic_id"))
    latest_branch_id = _text(latest.get("branch_id"))
    candidates: list[tuple[float, float, int, dict[str, Any], dict[str, Any], str]] = []
    for pair in rows:
        pair_topic = _text(pair.get("topic_id"))
        pair_branch = _text(pair.get("branch_id"))
        blocks = pair.get("assistant_structured_output") if isinstance(pair.get("assistant_structured_output"), list) else []
        pair_text = " ".join(_text(pair.get(key)) for key in (
            "topic", "user", "assistant_last_message", "april", "branch_summary", "memory_summary"
        ))
        pair_terms = set(_subject_tokens(pair_text))
        overlap = _subject_overlap(current_terms, pair_terms) if current_terms and pair_terms else 0.0
        topic_mismatch = bool(latest_topic_id and pair_topic and latest_topic_id != pair_topic)
        branch_mismatch = bool(latest_branch_id and pair_branch and latest_branch_id != pair_branch)
        # State Manager has already restricted this list to the authenticated
        # selected branch/history. A concrete noun match on an explicit mutation
        # is sufficient to reactivate a prior artifact even if a mistaken previous
        # answer created a sibling topic/branch. Unrelated artifacts remain gated.
        semantic_reactivation = bool(
            overlap >= 0.50
            and (mutation or (status_or_wait and pending_output and latest_request_mutation))
        )
        if (topic_mismatch or branch_mismatch) and not semantic_reactivation:
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            family = _artifact_family(block.get("type") or block.get("artifact_type") or block.get("kind") or block.get("renderer"))
            if family not in {"image", "diagram", "graph", "table", "formula", "code", "link", "copy", "file"}:
                continue
            if not _artifact_block_is_concrete(block, family):
                continue
            desc = " ".join(_text(block.get(key)) for key in ("title", "caption", "alt", "description", "explanation", "prompt"))
            desc_terms = set(_subject_tokens(desc))
            alignment = max(overlap, _subject_overlap(current_terms, desc_terms) if current_terms and desc_terms else 0.0)
            # A direct edit uses the most semantically aligned artifact. A status
            # follow-up may use the unique artifact family behind the unfinished turn.
            candidates.append((alignment, _stamp(pair), len(blocks), pair, block, family))

    if not candidates:
        return {}

    explicit_family = _explicit_artifact_followup_kind(current_request)
    operation_text = (current_request + " " + latest_user).lower().replace("ё", "е")
    spatial_mutation = bool(
        (mutation or (status_or_wait and pending_output and latest_request_mutation))
        and re.search(
            r"(?:вертик\w*|горизонт\w*|повер\w*|развер\w*|перевер\w*|rotate\w*|flip\w*|vertical|horizontal)",
            operation_text, re.IGNORECASE,
        )
    )
    explicit_raster_target = bool(re.search(
        r"(?:фото\w*|фотограф\w*|картинк\w*|изображени\w*|портрет\w*|снимк\w*|\bimage\b|\bphoto\b|\bpicture\b)",
        operation_text, re.IGNORECASE,
    ))
    if explicit_family:
        explicit_family = _artifact_family(explicit_family)
        family_filtered = [item for item in candidates if item[5] == explicit_family]
        if family_filtered:
            candidates = family_filtered
    elif spatial_mutation and not explicit_raster_target:
        # A request to turn a magnet vertically in the context of a field diagram
        # is a structured-diagram edit, not permission to reuse a nearby portrait.
        # Prefer semantically aligned non-raster renderer artifacts in this case.
        typed_candidates = [
            item for item in candidates
            if item[5] in {"diagram", "graph", "table", "formula", "code"}
            and item[0] >= 0.20
        ]
        if typed_candidates:
            preferred_typed_family = "diagram" if any(item[5] == "diagram" for item in typed_candidates) else max(
                {item[5] for item in typed_candidates},
                key=lambda family: max((item[0], item[1]) for item in typed_candidates if item[5] == family),
            )
            candidates = [item for item in typed_candidates if item[5] == preferred_typed_family]
    elif mutation:
        # Prefer the family whose saved source best matches the requested subject;
        # use recency only as a tie-breaker. A newer portrait must not outrank an
        # older magnet diagram when the current operation clearly refers to a magnet.
        best_alignment = max((item[0] for item in candidates), default=0.0)
        top_subject_candidates = [item for item in candidates if item[0] >= max(0.12, best_alignment - 0.08)]
        family_rank: dict[str, tuple[float, float]] = {}
        for item in top_subject_candidates or candidates:
            family = item[5]
            rank = (item[0], _stamp(item[3]))
            if family not in family_rank or rank > family_rank[family]:
                family_rank[family] = rank
        preferred_family = max(family_rank, key=family_rank.get) if family_rank else ""
        same_family = [item for item in candidates if item[5] == preferred_family]
        if same_family:
            candidates = same_family
    elif status_or_wait and pending_output:
        # For an unfulfilled delivery request, recover the family already present
        # in the exact same topic/branch. Do not guess a different renderer.
        latest_compatible = [item for item in candidates if item[3] is not latest]
        if latest_compatible:
            candidates = latest_compatible
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    best = candidates[0]
    # If a self-contained edit names a subject unrelated to every selected source,
    # decline the implicit binding instead of mutating a coincidental artifact.
    if mutation and current_terms and best[0] < 0.12 and len(candidates) > 1:
        return {}

    pair, block, family = best[3], deepcopy(best[4]), best[5]
    source_message_id = _text(pair.get("message_id") or pair.get("source_message_id"))
    operation = "complete_pending" if status_or_wait and pending_output else "revise"
    return {
        "family": family,
        "operation": operation,
        "source_message_id": source_message_id,
        "topic_id": _text(pair.get("topic_id")),
        "branch_id": _text(pair.get("branch_id")),
        "topic_origin_message_id": _text(pair.get("topic_origin_message_id") or pair.get("origin_message_id")),
        "revision_chain_id": _text(block.get("revision_chain_id") or block.get("artifact_id") or block.get("id") or source_message_id),
        "source_block": block,
        "source_summary": _text(block.get("caption") or block.get("explanation") or block.get("description") or pair.get("topic") or pair.get("user"))[:1200],
        "source_pair_user": _text(pair.get("user") or pair.get("user_text"))[:800],
        "source_pair_answer": _text(pair.get("assistant_last_message") or pair.get("april"))[:1600],
        "selection_method": "selected_authenticated_branch_artifact",
        "semantic_cross_branch_reactivation": bool(
            (mutation or (status_or_wait and pending_output and latest_request_mutation))
            and current_terms and pair_terms
            and _subject_overlap(current_terms, pair_terms) >= 0.50
            and ((latest_topic_id and _text(pair.get("topic_id")) and latest_topic_id != _text(pair.get("topic_id")))
                 or (latest_branch_id and _text(pair.get("branch_id")) and latest_branch_id != _text(pair.get("branch_id"))))
        ),
        "pending_previous_output": bool(pending_output),
        "affirmative_action_from_latest_answer": bool(affirmative_action),
        "correction_feedback_linked_to_latest_answer": bool(corrective_feedback),
        "latest_answer_message_id": _text(latest.get("message_id")),
    }

def _dialogue_image_source_candidates(dialogue_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Return raster sources only from the selected topic/branch and artifact family."""
    selected_artifact = dialogue_context.get("selected_source_artifact") if isinstance(dialogue_context.get("selected_source_artifact"), dict) else {}
    selected_family = _artifact_family(selected_artifact.get("family"))
    # A diagram/table/code revision must never fall through into the raster editor.
    if selected_family and selected_family != "image":
        return []
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    selected_pairs = dialogue_context.get("selected_pairs") or []
    # Search candidates are only ranking evidence. They are not permission to
    # attach a raster from a sibling topic in the same chat. Only State Manager's
    # selected branch pairs may supply an edit source.
    sources = list(selected_pairs)
    anchor = dialogue_context.get("anchor")
    selected_message_ids = {
        _text(item.get("message_id") or item.get("source_message_id"))
        for item in selected_pairs if isinstance(item, dict)
        and _text(item.get("message_id") or item.get("source_message_id"))
    }
    anchor_topic_id = _text(anchor.get("topic_id") or anchor.get("selected_topic_id")) if isinstance(anchor, dict) else ""
    anchor_branch_id = _text(anchor.get("branch_id") or anchor.get("active_branch_id")) if isinstance(anchor, dict) else ""
    if isinstance(anchor, dict):
        anchor_id = _text(anchor.get("message_id") or anchor.get("source_message_id"))
        if anchor_id:
            selected_message_ids.add(anchor_id)
    allow_selected_historical = bool(
        dialogue_context.get("contextual_history_match")
        or dialogue_context.get("historical_artifact_reactivation")
    )
    if isinstance(anchor, dict):
        sources.append(anchor)

    def contains_image_artifact(value: Any, depth: int = 0) -> bool:
        if depth > 5:
            return False
        if isinstance(value, dict):
            kind = _text(value.get("kind") or value.get("artifact_type") or value.get("type")).lower()
            renderer = _text(value.get("renderer") or value.get("viewer")).lower()
            if kind in {"image", "image_edit", "gallery", "photo", "picture"} or "galleryblock" in renderer:
                return True
            return any(contains_image_artifact(child, depth + 1) for child in value.values())
        if isinstance(value, list):
            return any(contains_image_artifact(child, depth + 1) for child in value[:80])
        return False

    for source in sources:
        if not isinstance(source, dict):
            continue
        source_topic_id = _text(source.get("topic_id") or source.get("selected_topic_id"))
        source_branch_id = _text(source.get("branch_id") or source.get("active_branch_id"))
        if anchor_topic_id and source_topic_id and source_topic_id != anchor_topic_id:
            continue
        if anchor_branch_id and source_branch_id and source_branch_id != anchor_branch_id:
            continue
        message_id = _text(source.get("message_id") or source.get("source_message_id"))
        same_dialog = bool(source.get("same_dialog"))
        selected_historical_source = bool(message_id and message_id in selected_message_ids)
        if not message_id or message_id not in selected_message_ids:
            continue
        if not message_id or message_id in seen:
            continue
        modalities = set(source.get("row_modalities") or [])
        evidence = _text(source.get("attachment_evidence"))
        structured = source.get("protected_structured_data")
        assistant_output = source.get("assistant_structured_output")
        assistant_artifacts = source.get("assistant_artifact_index")
        branch_artifacts = source.get("artifact_index")
        output_evidence = " ".join(
            _text(source.get(key)) for key in ("assistant_last_message", "april", "summary", "memory_summary")
        )
        output_evidence += " " + " ".join(
            _text(item.get(key))
            for collection in (assistant_artifacts, branch_artifacts, assistant_output)
            if isinstance(collection, list)
            for item in collection if isinstance(item, dict)
            for key in ("kind", "type", "artifact_type", "output_type", "artifact_family", "mime_type", "renderer", "viewer", "filename", "prompt", "caption", "alt", "summary", "description")
        )
        has_image = "image" in modalities or bool(re.search(
            r"(?i)(?:image[/_-](?:png|jpe?g|webp)|\.(?:png|jpe?g|webp)\b|\b(?:image|photo|picture|фото|фотограф|изображени|картинк)\b)",
            evidence,
        )) or contains_image_artifact(structured) or contains_image_artifact(assistant_artifacts) or contains_image_artifact(branch_artifacts) or contains_image_artifact(assistant_output)
        if not has_image:
            continue
        item = dict(source)
        item["message_id"] = message_id
        item["selected_historical_source"] = bool(selected_historical_source and not same_dialog)
        item["row_modalities"] = sorted(modalities | {"image"})
        if item.get("created_at") is None:
            item["created_at"] = item.get("topic_last_at") or item.get("topic_origin_at") or 0
        if item.get("turn_index") is None:
            item["turn_index"] = item.get("turn") or 0
        if not item.get("user"):
            item["user"] = item.get("user_text") or ""
        if not item.get("april"):
            item["april"] = item.get("summary") or item.get("april_text") or ""
        candidates.append(item)
        seen.add(message_id)
    return candidates


def _select_active_image_candidate(
    candidates: list[dict[str, Any]],
    source_terms: list[str],
    *,
    now_ts: float | None = None,
) -> str:
    """Choose one image from the active branch or an explicitly selected historical source."""
    now = float(now_ts if now_ts is not None else time.time())
    ranked: list[tuple[int, float, float, int, str]] = []
    source_token_set = set(_subject_tokens(" ".join(source_terms or [])))
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        # Historical rows are admitted only when State Manager already selected
        # their exact message as the matching topic/artifact; never scan old images broadly.
        if not bool(candidate.get("same_dialog")) and not bool(candidate.get("selected_historical_source")):
            continue
        if "image" not in set(candidate.get("row_modalities") or []):
            continue
        candidate_id = _text(candidate.get("message_id"))
        if not candidate_id:
            continue
        try:
            created_at = float(candidate.get("created_at") or 0.0)
        except (TypeError, ValueError, OverflowError):
            created_at = 0.0
        if created_at and (now - created_at > 24 * 60 * 60 or created_at > now + 60):
            continue
        artifact_descriptors = []
        for collection_key in ("assistant_artifact_index", "artifact_index", "assistant_structured_output"):
            collection = candidate.get(collection_key)
            if isinstance(collection, list):
                for descriptor in collection[:24]:
                    if isinstance(descriptor, dict):
                        artifact_descriptors.append(" ".join(
                            _text(descriptor.get(key)) for key in (
                                "kind", "type", "artifact_type", "output_type", "artifact_family",
                                "filename", "prompt", "caption", "alt", "summary", "description",
                            )
                        ))
        evidence = " ".join(
            _text(candidate.get(key))
            for key in ("topic", "user", "april", "assistant_last_message", "attachment_evidence", "memory_summary")
        ) + " " + " ".join(artifact_descriptors)
        evidence = evidence.lower().replace("ё", "е")
        hits = sum(1 for term in (source_terms or []) if term and term in evidence)
        evidence_token_set = set(_subject_tokens(evidence))
        semantic_source_match = _subject_overlap(source_token_set, evidence_token_set) if source_token_set and evidence_token_set else 0.0
        if source_terms and hits <= 0 and semantic_source_match < 0.18:
            continue
        ranked.append((hits, semantic_source_match, created_at, int(candidate.get("turn_index") or 0), candidate_id))
    if not ranked:
        return ""
    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return ranked[0][4]


def _select_image_edit_source(
    visual_context: list[dict[str, Any]],
    *,
    request_text: str = "",
) -> tuple[bytes, str, dict[str, Any]] | None:
    """Select the source matching the user's reference, not simply the latest raster.

    User-uploaded photos are the default edit source. An April-generated image wins
    only when the user explicitly points to the generated result. This prevents a
    recent unrelated image from replacing an older photograph that the user named.
    """
    candidates = [
        item for item in (visual_context or [])
        if isinstance(item, dict)
        and not bool(item.get("internal_reference_only"))
        and _text(item.get("asset_role")).lower() != "internal_reference"
        and _text(item.get("source_type")).lower() != "private_april_ui_reference"
    ]
    low_request = _text(request_text).lower().replace("ё", "е")
    prefers_generated = bool(re.search(
        r"(?:ты\s+(?:создал\w*|сгенерир\w*|нарис\w*|сделал\w*|выдал\w*)|"
        r"(?:сгенерированн\w*|созданн\w*)\s+тобой|твой\s+(?:рисунок|результат|рендер|фото|фотк\w*|картинк\w*)|"
        r"(?:твою|твою\s+же|твою\s+картинк\w*|твою\s+фотк\w*)|"
        r"которую\s+ты\s+(?:мне\s+)?(?:нарисовал\w*|создал\w*|выдал\w*|сгенерировал\w*)|"
        r"последн\w*\s+(?:картинк\w*|изображени\w*|иллюстрац\w*)|"
        r"(?:the\s+)?(?:image|picture|photo)\s+(?:you\s+)?(?:made|generated|created)|"
        r"latest\s+(?:generated\s+)?(?:image|picture|photo))",
        low_request, re.IGNORECASE,
    ))
    request_subjects = _image_source_subject_terms(low_request)
    decoded_candidates = [item for item in candidates if _decode_image_source_item(item)]
    relevance_by_id: dict[int, int] = {}
    for item in decoded_candidates:
        summary = " ".join(
            _text(item.get(key)) for key in ("analysis_summary", "filename", "prompt", "caption", "alt")
        ).lower().replace("ё", "е")
        relevance_by_id[id(item)] = sum(1 for term in request_subjects if term in summary)
    has_current_user_upload = any(
        not bool(item.get("recalled_from_memory"))
        and _text(item.get("asset_role") or "user_input").lower() not in {"april_output", "assistant_output", "generated"}
        for item in decoded_candidates
    )
    # If the exact selected branch contains an April-generated image and the user
    # requests a visual modification without attaching a new source, that saved
    # output is the edit source even when the short instruction does not repeat
    # "the picture you made" (for example: "добавь красные усы ему"). A fresh
    # user upload still keeps priority below.
    if (
        not has_current_user_upload
        and decoded_candidates
        and (_detect_contextual_image_edit(low_request) or _detect_image_modification(low_request))
    ):
        prefers_generated = True
    # When the user asks to revise the previous result without a new upload—most
    # importantly, to remove an unrequested arrow/marker—edit the generated result
    # so already-corrected content is preserved. A freshly attached user image
    # always keeps priority, even if the request also mentions removing a marker.
    overlay_removal_revision = bool(re.search(
        r"(?:\bбез\s+(?:(?:красн\w*|черн\w*|син\w*|зелен\w*)\s+)?"
        r"(?:стрелк\w*|указател\w*|марк\w*|подсветк\w*|обводк\w*|надпис\w*|"
        r"кружк\w*|аннотац\w*|arrow\w*|pointer\w*|marker\w*|highlight\w*|"
        r"callout\w*|annotation\w*)\b|"
        r"\b(?:убери(?:те)?|удали(?:те)?|сотри(?:те)?|remove|delete|erase)\b.{0,60}"
        r"(?:стрелк\w*|указател\w*|марк\w*|arrow\w*|pointer\w*|marker\w*))",
        low_request, re.IGNORECASE | re.DOTALL,
    ))
    if overlay_removal_revision and not has_current_user_upload:
        prefers_generated = True
    if request_subjects and not prefers_generated and not has_current_user_upload and decoded_candidates:
        # If the user explicitly names a source subject (e.g. "the photo with coins")
        # and none of the recalled image sidecars match it, don't modify an unrelated
        # generated result merely because it is the newest saved raster.
        if not any(relevance_by_id.get(id(item), 0) > 0 for item in decoded_candidates):
            return None

    def rank(item: dict[str, Any]) -> tuple[int, int, int, int]:
        role = _text(item.get("asset_role")).lower()
        is_output = role in {"april_output", "assistant_output", "generated"}
        is_current = not bool(item.get("recalled_from_memory"))
        summary = " ".join(
            _text(item.get(key)) for key in ("analysis_summary", "filename", "prompt", "caption", "alt")
        ).lower().replace("ё", "е")
        relevance = sum(1 for term in request_subjects if term in summary)
        role_rank = 0 if (is_output if prefers_generated else not is_output) else 1
        # Explicit references to an image made by April outrank a current attachment;
        # otherwise current uploads remain the default. Source-subject alignment is
        # evaluated before old active-work recency so an unrelated prior edit cannot win.
        sequence = int(item.get("sequence_index") or 9999)
        current_rank = (0 if is_current else 1) if not prefers_generated else 1
        return (current_rank, -relevance, role_rank, sequence)

    for item in sorted(candidates, key=rank):
        decoded = _decode_image_source_item(item)
        if decoded:
            raw, mime = decoded
            return raw, mime or _text(item.get("mime_type") or "image/png"), item
    return None


def _explicit_prior_asset_reference(value: Any) -> bool:
    low = _text(value).lower().replace("ё", "е")
    markers = (
        "предыдущее фото", "предыдущую картинку", "предыдущем фото", "прошлое фото",
        "раньше присылал", "которое я присылал", "который я присылал", "которую я присылал",
        "то фото", "та картинка", "тот файл", "предыдущий файл", "предыдущий код",
        "сравни с", "сравни это", "сравни с предыдущ", "вернись к фото", "вернись к файлу",
        "на той картинке", "на предыдущей картинке", "на старой картинке",
        "на этой канистре", "на этой фотке", "к этой фотке", "к этой фотографии", "к этой фотке", "эту фотку",
        "на этом фото", "на этой фотографии", "на этой картинке", "к этой картинке",
        "на этом изображении", "к этой иллюстрации", "к этой картинке", "к этому изображению",
        "ту иллюстрацию, которую ты нарисовала", "ту иллюстрацию, которую ты нарисовал",
        "ту картинку, которую ты нарисовала", "ту картинку, которую ты нарисовал",
        "которую ты мне нарисовала", "которую ты мне нарисовал", "которую ты создала",
        "на ней", "на нее", "на неё", "на нем", "на нём", "эту канистру",
        "фото с монет", "фотку с монет", "фотография с монет", "про фотку с монет",
        "this canister", "this photo", "this image", "this illustration", "that illustration", "on it",
        "that image", "previous image", "previous photo", "the earlier file",
        "the file i sent", "the image i sent", "compare with", "compare to previous",
    )
    return any(marker.replace("ё", "е") in low for marker in markers)


def _requires_original_asset(value: Any, kind: str, cached_summary: str) -> bool:
    """Decide whether a follow-up needs original bytes rather than its sidecar.

    A cached summary is the default continuity representation. Original bytes are
    reattached only when the user explicitly references an earlier asset or asks
    for exact extraction/verification/editing that a summary cannot safely supply.
    This gate does not decide whether to generate an image; Interpretation owns
    that decision independently.
    """
    text = _text(value).lower().replace("ё", "е")
    is_image_asset = str(kind or "").lower() in {"image", "image/png", "image/jpeg"}
    if is_image_asset and _detect_image_modification(text) and not _looks_like_referential_image_edit(text):
        # "Draw on a photo" without an attachment does not identify which old
        # image is intended. Do not silently borrow a historical picture.
        return False
    if is_image_asset and (
        _looks_like_referential_image_edit(text)
        or (_detect_contextual_image_edit(text) and not _detect_image_modification(text))
    ):
        return True
    is_video_asset = str(kind or "").lower() in {"video", "video/mp4", "video/quicktime", "video/webm", "video/x-msvideo"}
    if is_video_asset and re.search(
        r"(?iu)(?:обреж|обрез|выреж|укорот|нареж|склей|соедин|встав|добав|налож|улучш|лучше|ярче|качество|красив|почист|стабилиз|кадрир|перемонтаж|смонтир|измен|редакт|передел|анализ|проанализ|посмотр|опиш|содерж|что\s+на\s+видео|trim|cut|splice|insert|overlay|enhance|improve|better|sharpen|denoise|stabili[sz]e|crop|edit|analy[sz]e|video|clip)",
        text,
    ):
        return True
    if not cached_summary or _explicit_prior_asset_reference(text):
        return True

    exact_read_markers = (
        "что написано", "что там написано", "прочитай текст", "прочти текст",
        "прочитай номер", "какой номер", "номер документа", "текст на фото",
        "текст на изображении", "перепиши текст", "проверь данные на",
        "приблизь", "увеличь фрагмент", "разбери мелкий текст",
        "read the text", "what does it say", "extract the text", "read the number",
        "zoom in", "verify the details", "transcribe the image", "ocr this",
        "по этому фото", "по этой фотографии", "по этой картинке", "на основе фото",
        "на основе этой картинки", "используй фото как референс", "используй картинку как референс",
        "сделай вариант по фото", "как на этой фотографии", "отредактируй изображение",
    )
    if any(marker in text for marker in exact_read_markers):
        return True

    if str(kind or "").lower() in {"file", "text_file"}:
        source_edit_markers = (
            "исправь код", "исправь файл", "измени файл", "обнови код",
            "улучши код", "оптимизируй код", "перепиши код", "улучши файл",
            "найди ошибку в", "покажи полный код", "разбери строку",
            "исправь этот скрипт", "refactor the code", "fix the code",
            "improve the code", "optimize the code", "rewrite the code",
            "edit the file", "patch the source", "show the full source",
            "trace the bug in",
        )
        if any(marker in text for marker in source_edit_markers):
            return True

    return False


def _source_code_from_block(block: dict[str, Any]) -> tuple[str, str, str] | None:
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
    if not payload and isinstance(block.get("spec"), dict):
        payload = block["spec"]
    signal = block.get("render_signal") if isinstance(block.get("render_signal"), dict) else {}
    signal_payload = signal.get("payload") if isinstance(signal.get("payload"), dict) else {}
    language = _text(block.get("language") or block.get("lang") or payload.get("language") or payload.get("lang") or "text").lower()
    filename = _text(block.get("filename") or payload.get("filename") or payload.get("name") or "")
    code_value = next((value for value in (
        block.get("code"), block.get("source_code"), block.get("content"), block.get("text"),
        payload.get("code"), payload.get("source_code"), payload.get("source"), payload.get("content"), payload.get("text"),
        signal_payload.get("code"), signal_payload.get("source_code"), signal_payload.get("source"), signal_payload.get("content"), signal_payload.get("text"),
    ) if isinstance(value, str) and value.strip()), "")
    # Do not call _text() on source code: leading/trailing whitespace and the final
    # newline are part of the generated file's exact contents.
    code = code_value
    if not code.strip():
        return None
    # Accept a single fenced block while preserving internal source lines.
    match = re.fullmatch(r"```[\w.+-]*\s*\n(.*?)\n```", code, flags=re.S)
    if match:
        code = match.group(1)
    extensions = {
        "python": "py", "py": "py", "javascript": "js", "js": "js",
        "typescript": "ts", "ts": "ts", "tsx": "tsx", "jsx": "jsx",
        "json": "json", "sql": "sql", "bash": "sh", "shell": "sh",
        "html": "html", "css": "css", "yaml": "yml", "toml": "toml",
        "markdown": "md", "md": "md", "text": "txt",
    }
    filename_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    allowed_exts = {"py", "js", "ts", "tsx", "jsx", "json", "sql", "sh", "html", "css", "yml", "toml", "md", "txt"}
    # The declared source language outranks a misleading provider filename
    # extension (e.g. Python content named output.txt).
    ext = extensions.get(language) or (filename_ext if filename_ext in allowed_exts else "txt")
    return code, language, ext


def _persist_asset_analysis_summaries(
    uid: str,
    identity: dict[str, str],
    attachment_index: list[dict[str, Any]],
    memory_record: Any,
) -> int:
    """Keep provider-grounded attachment summaries in the canonical memory record."""
    if not isinstance(memory_record, dict):
        return 0

    allowed: list[dict[str, str]] = []
    for item in attachment_index:
        if not isinstance(item, dict):
            continue
        role = _text(item.get("asset_role") or "user_input")
        kind = _text(item.get("kind")).lower()
        if role != "user_input" or kind not in {"image", "text_file", "file", "video"}:
            continue
        if not bool(item.get("source_bytes_attached", True)):
            continue
        filename = os.path.basename(_text(item.get("filename")))[:240]
        message_id = _text(item.get("asset_message_id") or identity.get("message_id"))
        if filename and message_id:
            allowed.append({"filename": filename, "kind": kind, "message_id": message_id, "role": role})

    # De-duplicate index entries contributed by both metadata and content readers.
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in allowed:
        key = (item["message_id"], item["filename"], item["kind"])
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    allowed = deduped
    if not allowed:
        return 0

    raw_summaries = memory_record.get("attachment_summaries")
    summaries = [dict(item) for item in raw_summaries if isinstance(item, dict)] if isinstance(raw_summaries, list) else []

    # Compatibility with providers that return the established memory fields but
    # omit per-asset records: only use a fallback when one-to-one attribution is
    # unambiguous. Never copy a composite answer onto every attached file.
    if not summaries:
        images = [item for item in allowed if item["kind"] == "image"]
        files = [item for item in allowed if item["kind"] in {"file", "text_file"}]
        observations = memory_record.get("visual_observations")
        if len(images) == 1 and isinstance(observations, list) and observations:
            summaries.append({
                **images[0],
                "asset_message_id": images[0]["message_id"],
                "summary": "; ".join(_text(item) for item in observations if _text(item))[:1200],
            })
        file_purpose = _text(memory_record.get("file_purpose"))
        if len(files) == 1 and file_purpose:
            symbols = memory_record.get("code_symbols")
            symbol_text = ", ".join(_text(item) for item in symbols[:8] if _text(item)) if isinstance(symbols, list) else ""
            summaries.append({
                **files[0],
                "asset_message_id": files[0]["message_id"],
                "summary": (file_purpose + (f" Key elements: {symbol_text}" if symbol_text else ""))[:1200],
            })

    changed = 0
    for summary_item in summaries[:12]:
        filename = os.path.basename(_text(summary_item.get("filename")))[:240]
        kind = _text(summary_item.get("kind")).lower()
        summary_text = _text(summary_item.get("summary"))[:1200]
        details = summary_item.get("key_details")
        if not isinstance(details, list):
            details = []
        requested_message_id = _text(summary_item.get("asset_message_id") or summary_item.get("message_id"))
        if requested_message_id in {"current", "this_message"}:
            requested_message_id = _text(identity.get("message_id"))
        candidates = [
            item for item in allowed
            if item["filename"] == filename
            and (not kind or item["kind"] == kind)
            and (not requested_message_id or item["message_id"] == requested_message_id)
        ]
        if not candidates and not requested_message_id and filename:
            candidates = [item for item in allowed if item["filename"] == filename and (not kind or item["kind"] == kind)]
        if len(candidates) != 1:
            continue
        target = candidates[0]
        if target["role"] != "user_input" or not summary_text:
            continue
        index_matches = [
            item for item in attachment_index
            if isinstance(item, dict)
            and os.path.basename(_text(item.get("filename")))[:240] == target["filename"]
            and _text(item.get("kind")).lower() == target["kind"]
            and _text(item.get("asset_message_id") or identity.get("message_id")) == target["message_id"]
            and _text(item.get("asset_role") or "user_input") == "user_input"
        ]
        if len(index_matches) != 1:
            continue
        # These bounded semantic fields are saved as part of structured_request
        # inside dialogue_memory; no sidecar-table update is required.
        index_matches[0]["analysis_summary"] = summary_text
        index_matches[0]["analysis_key_details"] = [
            _text(item)[:220] for item in details if _text(item)
        ][:8]
        changed += 1

    if changed:
        print(
            "STATE: DIALOGUE MEMORY ATTACHMENT SUMMARIES INDEXED "
            + json.dumps({"count": changed, "source": "provider_attachment_summaries"}, ensure_ascii=False),
            flush=True,
        )
    return changed


def _bounded_text_file_excerpt(value: Any, limit: int) -> tuple[str, bool]:
    """Bound recalled document text while retaining both its opening and ending."""
    source = _text(value)
    maximum = max(256, int(limit or 0))
    if len(source) <= maximum:
        return source, False
    marker = "\n\n[… middle omitted to fit this plan's single-request context …]\n\n"
    available = max(1, maximum - len(marker))
    head = int(available * 0.68)
    tail = available - head
    return source[:head] + marker + (source[-tail:] if tail else ""), True


def _restore_selected_assets(
    uid: str,
    identity: dict[str, str],
    dialogue_context: dict[str, Any],
    visual_context: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
    file_inputs: list[dict[str, Any]],
    file_contents: list[dict[str, Any]],
    current_request: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Restore sidecars for the selected authenticated turn and original bytes on demand.

    Current uploads take precedence. A known older asset is represented by its
    semantic sidecar for ordinary continuity; original bytes are reattached only
    when precise inspection, editing, comparison, or an uncached first analysis is
    required.
    """
    has_current_asset = bool(visual_context or file_inputs or file_contents)
    explicit_asset_reference = _explicit_prior_asset_reference(current_request)
    relation = _text(dialogue_context.get("relation")).upper()
    artifact_recovery = dialogue_context.get("artifact_recovery") if isinstance(dialogue_context.get("artifact_recovery"), dict) else {}
    # A compact noun+subject request is itself a complete semantic request for
    # the image object (for example, "Да, фото Николы"). It need not repeat a
    # retrieval verb when the State Manager has already selected the relevant
    # authenticated branch. This is compositional evidence, not a phrase trigger.
    short_image_object_request = bool(
        relation == "CONTINUE" and _bare_image_object_request(current_request)
    )
    image_delivery_invitation_reply = bool(
        short_image_object_request and _latest_answer_offers_image(dialogue_context)
    )
    image_retrieval = bool(
        relation == "CONTINUE"
        and re.search(r"(?:фото\w*|фотк\w*|фотограф\w*|снимк\w*|картинк\w*|изображен\w*|\bimage\b|\bphoto\b|\bpicture\b)", current_request, re.I)
        and (
            re.search(r"(?:покаж\w*|подним\w*|подым\w*|верни\w*|восстанов\w*|достань\w*|найди\w*|вытащи\w*|вывед\w*|отобраз\w*|show|restore|recover|retrieve|bring\s+back|display|find)", current_request, re.I)
            or short_image_object_request
        )
        and not re.search(r"(?:добав\w*|дорис\w*|измени\w*|отредактир\w*|замени\w*|удали\w*|убери\w*|передел\w*|исправ\w*|add|edit|change|modify|revise|remove)", current_request, re.I)
        and (
            _text(artifact_recovery.get("family")).lower() == "image"
            or bool(dialogue_context.get("contextual_history_match"))
            or explicit_asset_reference
            or short_image_object_request
        )
    )
    referential_edit = bool(
        _looks_like_referential_image_edit(current_request)
        or dialogue_context.get("image_edit_reference")
        or (
            isinstance(dialogue_context.get("effective_interpretation"), dict)
            and _text(dialogue_context["effective_interpretation"].get("saved_artifact_followup_kind")).lower() == "image"
            and (_detect_image_modification(current_request) or _detect_contextual_image_edit(current_request))
        )
    )
    # A recalled generated output is not necessarily the source being referenced.
    # Continue into source retrieval for image edits even when the current branch
    # contains a different restored raster (for example, a prior accidental image).
    current_has_user_upload = any(
        isinstance(item, dict)
        and _text(item.get("asset_role") or "user_input").lower() not in {"april_output", "assistant_output", "generated"}
        and not bool(item.get("recalled_from_memory"))
        and _decode_image_source_item(item)
        for item in (visual_context or [])
    )
    if has_current_asset and current_has_user_upload and not explicit_asset_reference and not image_retrieval:
        # The user-uploaded image is already in visual_context from bot.py. Keep it
        # intact for the Executor's _select_image_edit_source rather than replacing
        # it with a recalled assistant output from history.
        if referential_edit:
            _apr_timing_log(
                "current_upload_preserved_as_image_edit_source",
                None,
                visual_items=len(visual_context),
                current_user_uploads=sum(
                    1 for item in visual_context
                    if isinstance(item, dict)
                    and not item.get("recalled_from_memory")
                    and _text(item.get("asset_role") or "user_input").lower() not in {"april_output", "assistant_output", "generated"}
                    and _decode_image_source_item(item)
                ),
            )
        return visual_context, attachments, file_inputs, file_contents, []
    if has_current_asset and not explicit_asset_reference and not referential_edit and not image_retrieval:
        return visual_context, attachments, file_inputs, file_contents, []

    selected = dialogue_context.get("selected_pairs") or []
    anchor = dialogue_context.get("anchor") or {}
    selected_message_ids = {
        _text(item.get("message_id") or item.get("source_message_id"))
        for item in selected if isinstance(item, dict)
        and _text(item.get("message_id") or item.get("source_message_id"))
    }
    if isinstance(anchor, dict):
        _anchor_selected_id = _text(anchor.get("message_id") or anchor.get("source_message_id"))
        if _anchor_selected_id:
            selected_message_ids.add(_anchor_selected_id)
    recovery_source_id = _text(artifact_recovery.get("source_message_id"))
    message_ids: list[str] = []
    if isinstance(anchor, dict) and _text(anchor.get("message_id")):
        message_ids.append(_text(anchor.get("message_id")))
    for item in selected:
        if isinstance(item, dict) and _text(item.get("message_id")):
            message_ids.append(_text(item.get("message_id")))
    message_ids = list(dict.fromkeys(message_ids))[:8]

    # The current hot scene is checked before any broad/history branch. For an
    # image retrieval or edit, select the concrete image from the State Manager's
    # already-selected branch; never scan or attach unrelated saved pictures.
    if referential_edit or image_retrieval:
        candidates = _dialogue_image_source_candidates(dialogue_context)
        source_terms = _image_source_subject_terms(current_request)
        candidate_ids = {
            _text(item.get("message_id")) for item in candidates if isinstance(item, dict)
        }
        selected_image_id = (
            recovery_source_id
            if recovery_source_id and recovery_source_id in candidate_ids
            else _select_active_image_candidate(candidates, source_terms)
        )
        # If morphology in a short edit phrase describes only the requested addition
        # (e.g. "красные усы"), it is not a source-photo identifier. When State
        # Manager has already selected the exact active/history branch and that
        # branch contains exactly one eligible image, use that unique source rather
        # than asking the user to upload an image that April itself just created.
        eligible_candidates = [
            item for item in candidates
            if isinstance(item, dict)
            and (bool(item.get("same_dialog")) or bool(item.get("selected_historical_source")))
            and "image" in set(item.get("row_modalities") or [])
            and _text(item.get("message_id"))
        ]
        unique_branch_fallback = False
        if not selected_image_id and not source_terms and len(eligible_candidates) == 1:
            selected_image_id = _select_active_image_candidate(eligible_candidates, [])
            unique_branch_fallback = bool(selected_image_id)
        message_ids = [selected_image_id] if selected_image_id else []
        selection_method = (
            "source_subject_match" if source_terms and selected_image_id and not unique_branch_fallback
            else "single_selected_branch_image_fallback" if unique_branch_fallback
            else "latest_image_in_active_dialogue" if selected_image_id
            else "no_compatible_image_in_selected_branch"
        )
        print(
            "[APRIL_ACTIVE_IMAGE_SOURCE_RESOLUTION] " + json.dumps({
                "method": selection_method,
                "source_terms": source_terms[:3],
                "candidate_images": len(candidates),
                "selected_message_key": selected_image_id[:48] if selected_image_id else "",
                "same_dialog_only": not bool(dialogue_context.get("historical_artifact_reactivation") or dialogue_context.get("contextual_history_match")),
                "purpose": "retrieve_saved_image" if image_retrieval else "edit_selected_image",
                "historical_source_selected": bool(selected_image_id and selected_image_id in selected_message_ids and not next((bool(item.get("same_dialog")) for item in candidates if _text(item.get("message_id")) == selected_image_id), True)),
            }, ensure_ascii=False),
            flush=True,
        )

    # Semantic search can label a referential edit as NEW when the user's current
    # sentence names a visible object (e.g. "на этой канистре") but the previous
    # turn's user text was only "Что здесь?". In that narrow case, restore the most
    # recent same-dialog image candidate within Premium's 24-hour retention window.
    # A generic "draw on a photo" request must never silently borrow an older image:
    # when no source is attached, the Premium Interpreter decides whether the user
    # wants a new image or explicitly refers to a particular existing source.
    fallback_used = False
    if relation != "CONTINUE" and not (not has_current_asset and (referential_edit or image_retrieval)):
        return visual_context, attachments, file_inputs, file_contents, []
    if not has_current_asset and (referential_edit or image_retrieval) and not message_ids:
        candidates = _dialogue_image_source_candidates(dialogue_context)
        now_ts = time.time()
        subject_terms = _image_source_subject_terms(current_request)
        selected_image_id = _select_active_image_candidate(candidates, subject_terms, now_ts=now_ts)
        eligible_candidates = [
            item for item in candidates
            if isinstance(item, dict)
            and (bool(item.get("same_dialog")) or bool(item.get("selected_historical_source")))
            and "image" in set(item.get("row_modalities") or [])
            and _text(item.get("message_id"))
        ]
        if not selected_image_id and not subject_terms and len(eligible_candidates) == 1:
            selected_image_id = _select_active_image_candidate(eligible_candidates, [], now_ts=now_ts)
        if selected_image_id:
            message_ids = [selected_image_id]
            fallback_used = True
        elif relation != "CONTINUE":
            return visual_context, attachments, file_inputs, file_contents, []
    if not message_ids:
        return visual_context, attachments, file_inputs, file_contents, []
    # Binary sidecars are scoped to the same message row as dialogue_memory.
    # Only the selected topic/turn IDs are read; no global asset scan is performed.
    rows = _load_premium_assets(uid, message_ids)
    # PostgreSQL is the durable source for generated output bytes. File sidecars
    # remain a fast path, but a container restart must not make a saved image
    # disappear from a continued scene.
    try:
        from storage import load_dialogue_asset_payloads
        database_rows = load_dialogue_asset_payloads(uid, message_ids)
    except Exception:
        database_rows = []
    import base64
    import json as _json
    existing_asset_keys = set()
    for asset in rows:
        raw_existing = bytes(asset.get("content") or b"")
        existing_asset_keys.add((_text(asset.get("message_id")), hashlib.sha256(raw_existing).hexdigest()))
    for database_row in database_rows:
        payloads = database_row.get("asset_payloads") if isinstance(database_row, dict) else []
        if isinstance(payloads, str):
            try:
                payloads = _json.loads(payloads)
            except (TypeError, ValueError):
                payloads = []
        if not isinstance(payloads, list):
            continue
        for payload in payloads:
            if not isinstance(payload, dict) or _text(payload.get("kind")).lower() not in {"image", "text_file", "file", "video"}:
                continue
            encoded = _text(payload.get("content_base64"))
            if not encoded:
                continue
            try:
                content = base64.b64decode(encoded, validate=True)
            except Exception:
                continue
            if not content:
                continue
            message_key = _text(payload.get("message_id") or database_row.get("message_id"))
            digest = _text(payload.get("sha256")) or hashlib.sha256(content).hexdigest()
            asset_key = (message_key, digest)
            if asset_key in existing_asset_keys:
                continue
            existing_asset_keys.add(asset_key)
            durable_kind = _text(payload.get("kind")).lower()
            durable_mime = _text(payload.get("mime_type") or ("image/png" if durable_kind == "image" else "video/mp4" if durable_kind == "video" else "text/plain"))
            rows.append({
                "message_id": message_key,
                "filename": _text(payload.get("filename") or ("april-generated-image.png" if durable_kind == "image" else "april-generated-video.mp4" if durable_kind == "video" else "april-generated-file.txt")),
                "kind": durable_kind,
                "mime_type": durable_mime,
                "content": content,
                "size_bytes": len(content),
                "asset_role": _text(payload.get("asset_role") or "april_output"),
                "metadata": {
                    "source_type": _text(payload.get("source_type") or "april_generated"),
                    "asset_role": _text(payload.get("asset_role") or "april_output"),
                    "output_type": _text(payload.get("output_type") or ("image" if durable_kind == "image" else "video" if durable_kind == "video" else "file")),
                    "sequence_index": int(payload.get("sequence_index") or 9999),
                    "video_frame_count": int(payload.get("video_frame_count") or 0),
                    "language": _text(payload.get("language")),
                    "prompt": _text(payload.get("prompt"))[:1200],
                    "caption": _text(payload.get("caption"))[:600],
                    "alt": _text(payload.get("alt"))[:240],
                    "analysis_summary": _text(payload.get("analysis_summary"))[:1200],
                    "user_request": _text(payload.get("user_request"))[:1000],
                    "april_response": _text(payload.get("april_response"))[:600],
                    "width": int(payload.get("width") or 0),
                    "height": int(payload.get("height") or 0),
                    "operation": _text(payload.get("operation") or "generate"),
                    "derived_from_message_id": _text(payload.get("derived_from_message_id")),
                    "source_asset_role": _text(payload.get("source_asset_role")),
                },
            })
    def _asset_sequence_index(asset: dict[str, Any]) -> int:
        metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
        try:
            return int(metadata.get("sequence_index")) if metadata.get("sequence_index") is not None else 9999
        except (TypeError, ValueError, OverflowError):
            return 9999

    rows.sort(key=_asset_sequence_index)
    restored_meta: list[dict[str, Any]] = []
    for asset in rows:
        raw = bytes(asset.get("content") or b"")
        if not raw:
            continue
        kind = _text(asset.get("kind")).lower()
        filename = _text(asset.get("filename") or "attachment")
        mime_type = _text(asset.get("mime_type") or "application/octet-stream")
        asset_metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
        source_type = _text(asset_metadata.get("source_type") or kind)
        asset_role = _text(
            asset.get("asset_role")
            or asset_metadata.get("asset_role")
            or ("april_output" if source_type in {"april_generated", "generated_image", "april_output", "generated_file"} else "user_input")
        )
        analysis_summary = _text(
            asset_metadata.get("analysis_summary")
            or asset_metadata.get("caption")
            or asset_metadata.get("prompt")
            or asset_metadata.get("april_response")
        )[:1200]
        try:
            sequence_index = int(asset_metadata.get("sequence_index")) if asset_metadata.get("sequence_index") is not None else 9999
        except (TypeError, ValueError, OverflowError):
            sequence_index = 9999
        analysis_key_details = asset_metadata.get("analysis_key_details")
        if not isinstance(analysis_key_details, list):
            analysis_key_details = []
        analysis_key_details = [_text(item)[:220] for item in analysis_key_details if _text(item)][:8]
        restore_original = _requires_original_asset(current_request, kind, analysis_summary)
        common = {
            "filename": filename,
            "content_type": mime_type,
            "mime_type": mime_type,
            "sequence_index": sequence_index,
            "kind": kind,
            "size_bytes": int(asset.get("size_bytes") or len(raw)),
            "source_type": source_type,
            "asset_role": asset_role,
            "output_type": _text(asset_metadata.get("output_type")),
            "provider_readable": True,
            "recalled_from_memory": True,
            "asset_message_id": _text(asset.get("message_id")),
            "analysis_summary": analysis_summary,
            "analysis_key_details": analysis_key_details,
            "requires_original_analysis": restore_original,
        }
        if kind == "video" and restore_original:
            common["video_data_uri"] = _mime_data_uri(raw, mime_type if mime_type.startswith("video/") else "video/mp4")
        metadata_item = {k: common[k] for k in ("filename", "mime_type", "kind", "sequence_index", "asset_role", "output_type", "asset_message_id", "analysis_summary", "analysis_key_details")}
        metadata_item.update({
            "prompt": _text(asset_metadata.get("prompt"))[:1200],
            "caption": _text(asset_metadata.get("caption") or asset_metadata.get("analysis_summary") or asset_metadata.get("prompt"))[:600],
            "alt": _text(asset_metadata.get("alt") or asset_metadata.get("caption") or asset_metadata.get("prompt"))[:240],
            "derived_from_message_id": _text(asset_metadata.get("derived_from_message_id")),
        })
        if asset_role.lower() in {"april_output", "assistant_output", "generated"} and (kind == "image" or mime_type.startswith("image/")):
            # This is an answer artifact, not a user-uploaded picture. Keep its
            # bytes available for the Gallery renderer, but never feed it back as
            # an input image that would cause analyze_image to swallow the output.
            metadata_item["_content_data_uri"] = _mime_data_uri(raw, mime_type if mime_type.startswith("image/") else "image/png")
            metadata_item["width"] = int(asset_metadata.get("width") or 0)
            metadata_item["height"] = int(asset_metadata.get("height") or 0)
            metadata_item["prompt"] = _text(asset_metadata.get("prompt"))[:1200]
            # Generated images are not input images during ordinary follow-ups.
            # For an explicit edit, however, the latest April output is often the
            # correct source (e.g. "make it brighter" after a generated picture).
            relation_for_asset = _text(dialogue_context.get("relation")).upper()
            should_use_saved_output_as_edit_source = bool(
                _looks_like_referential_image_edit(current_request)
                or dialogue_context.get("image_edit_reference")
                or _text(artifact_recovery.get("family")).lower() == "image"
                or (
                    relation_for_asset == "CONTINUE"
                    and (
                        _detect_contextual_image_edit(current_request)
                        or _detect_image_modification(current_request)
                    )
                )
            )
            if should_use_saved_output_as_edit_source:
                visual_context.append({
                    "type": "input_image",
                    "image_url": metadata_item["_content_data_uri"],
                    "filename": filename,
                    "source_type": source_type,
                    "mime_type": mime_type,
                    "sequence_index": sequence_index,
                    "recalled_from_memory": True,
                    "asset_message_id": common["asset_message_id"],
                    "asset_role": asset_role,
                    "output_type": common["output_type"],
                    # Keep the original scene description attached to the raster.
                    # The selector uses these fields to identify a user's referential
                    # edit ("add a ship to this ocean photo") after a history restore.
                    "prompt": _text(asset_metadata.get("prompt"))[:1200],
                    "caption": _text(asset_metadata.get("caption") or asset_metadata.get("analysis_summary") or asset_metadata.get("prompt"))[:600],
                    "alt": _text(asset_metadata.get("alt") or asset_metadata.get("caption") or asset_metadata.get("prompt"))[:240],
                    "analysis_summary": analysis_summary or _text(asset_metadata.get("prompt"))[:1200],
                    "analysis_key_details": analysis_key_details,
                    "derived_from_message_id": _text(asset_metadata.get("derived_from_message_id")),
                    "requires_original_analysis": True,
                })
            restored_meta.append(metadata_item)
            continue

        attachments.append(common)
        restored_meta.append(metadata_item)

        # An April-generated video is normally an output artifact, not model input.
        # Reattach its original bytes only after this request explicitly asks C_VIDEO
        # to inspect or edit that selected artifact; ordinary replies remain metadata-only.
        if kind == "video" and asset_role.lower() in {"april_output", "assistant_output", "generated"} and not restore_original:
            continue

        # Recalled assets with a valid sidecar normally enter the dialogue as
        # semantic context only. Reattach the original bytes for precise reads,
        # explicit references, modifications, or when no sidecar exists yet.
        if not restore_original:
            continue

        if kind == "image" or mime_type.startswith("image/"):
            data_uri = _mime_data_uri(raw, mime_type if mime_type.startswith("image/") else "image/png")
            visual_context.append({
                "type": "input_image",
                "image_url": data_uri,
                "filename": filename,
                "source_type": common["source_type"],
                "mime_type": mime_type,
                "sequence_index": sequence_index,
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
        elif kind == "video":
            # Recreate the same sampled-frame visual context used for a current
            # upload. Never ask the language model to infer video content from a
            # filename or an opaque binary attachment.
            try:
                restored_frames = _extract_video_frames(raw, filename=filename, max_frames=6)
                restored_video_error = ""
            except Exception as video_restore_error:
                restored_frames, restored_video_error = [], type(video_restore_error).__name__
            if restored_frames:
                for frame_index, frame in enumerate(restored_frames):
                    visual_context.append({
                        "type": "input_image",
                        "image_url": frame.get("image_url") or frame.get("data_uri"),
                        "filename": f"{filename}-frame-{frame_index + 1:02d}.jpg",
                        "source_type": "recalled_video_frame",
                        "mime_type": "image/jpeg",
                        "sequence_index": sequence_index + frame_index,
                        "recalled_from_memory": True,
                        "asset_message_id": common["asset_message_id"],
                        "asset_role": asset_role,
                        "output_type": common["output_type"],
                        "analysis_summary": analysis_summary,
                        "analysis_key_details": analysis_key_details,
                        "requires_original_analysis": True,
                    })
            else:
                print(
                    "STATE: RECALLED VIDEO FRAME EXTRACTION FAILED "
                    + json.dumps({"message_id": common["asset_message_id"], "error": _text(restored_video_error)[:120]}, ensure_ascii=False),
                    flush=True,
                )
        elif kind == "text_file":
            # Re-decode the preserved original bytes instead of trusting the
            # text_content sidecar: older versions stored only the first 18k
            # characters there, so preferring it would keep old assets clipped
            # even after the input-reader limit is raised.
            decoded_source = _decode_saved_text(raw)
            text_value = decoded_source or _text(asset.get("text_content"))
            source_chars = len(text_value)
            reader_truncated = source_chars > 48000
            file_contents.append({
                "filename": filename,
                "mime_type": mime_type or "text/plain",
                "sequence_index": sequence_index,
                "content": text_value[:48000],
                "size_bytes": len(raw),
                "reader_truncated": reader_truncated,
                "source_chars": source_chars,
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
        else:
            file_inputs.append({
                "type": "input_file",
                "filename": filename,
                "sequence_index": sequence_index,
                "file_data": _mime_data_uri(raw, mime_type),
                "mime_type": mime_type,
                "size_bytes": len(raw),
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
    if file_contents:
        # Premium has a 3,600-token input ceiling, not an unlimited document
        # window. Bound restored sidecars to the same 6k-character context size
        # used for newly uploaded Premium text files.
        total_budget = 6000
        restored_text_budget = max(256, total_budget // max(1, len(file_contents)))
        for file_item in file_contents:
            if not isinstance(file_item, dict):
                continue
            original_text = _text(file_item.get("persistence_content") or file_item.get("content"))
            file_item.setdefault("persistence_content", original_text)
            source_chars = int(file_item.get("source_chars") or len(original_text))
            file_item["source_chars"] = source_chars
            excerpt, was_excerpted = _bounded_text_file_excerpt(original_text, restored_text_budget)
            file_item["content"] = excerpt
            file_item["reader_truncated"] = bool(file_item.get("reader_truncated")) or was_excerpted

    if restored_meta:
        # Do not place OCR or semantic details from documents into operational
        # logs. The returned metadata still carries the sidecar into Provider.
        log_assets = [
            {
                "filename": item.get("filename"),
                "kind": item.get("kind"),
                "asset_role": item.get("asset_role"),
                "asset_message_id": item.get("asset_message_id"),
                "analysis_cached": bool(item.get("analysis_summary")),
            }
            for item in restored_meta
        ]
        print(
            "STATE: DIALOGUE ASSETS RESTORED "
            + json.dumps({"count": len(restored_meta), "assets": log_assets}, ensure_ascii=False),
            flush=True,
        )
    return visual_context, attachments, file_inputs, file_contents, restored_meta


def _image_payload_bytes(value: Any) -> tuple[bytes, str] | None:
    """Extract generated image bytes for binary asset persistence, if present."""
    import base64
    visited = 0
    stack = [value]
    while stack and visited < 500:
        visited += 1
        item = stack.pop()
        if isinstance(item, dict):
            for key in ("image_data_uri", "data_uri", "file_data_uri", "image_url", "src", "url", "image"):
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate.startswith("data:image/") and ";base64," in candidate:
                    header, encoded = candidate.split(",", 1)
                    mime = header[5:].split(";", 1)[0] or "image/png"
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                        if raw:
                            return raw, mime
                    except Exception:
                        pass
            for key in ("image_base64", "base64", "b64_json", "content_base64"):
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate:
                    try:
                        raw = base64.b64decode(candidate, validate=True)
                        if raw:
                            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                                return raw, "image/png"
                            if raw.startswith(b"\xff\xd8\xff"):
                                return raw, "image/jpeg"
                            if raw.startswith((b"GIF87a", b"GIF89a")):
                                return raw, "image/gif"
                            if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
                                return raw, "image/webp"
                    except Exception:
                        pass
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            stack.extend(v for v in item if isinstance(v, (dict, list)))
    return None


def _strip_inline_binary(value: Any) -> Any:
    """Keep canonical dialogue-memory JSON compact by stripping inline binary payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in {
                "image_base64", "image_data_uri", "data_uri", "file_data", "file_data_uri",
                "file_base64", "content_base64", "audio_base64", "video_base64",
                "audio_data_uri", "video_data_uri", "base64", "b64_json",
            }:
                continue
            if (
                low in {"image_url", "src", "url", "image"}
                and isinstance(item, str)
                and item.startswith("data:")
                and ";base64," in item
            ):
                continue
            cleaned[key] = _strip_inline_binary(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_inline_binary(item) for item in value]
    if isinstance(value, str):
        # Also catch a data URI embedded in a larger JSON/text field, not only
        # values that consist solely of the URI.
        if value.startswith("data:") and ";base64," in value:
            return "[binary payload omitted from persistent dialogue memory]"
        return re.sub(
            r"data:[^,\s;]+(?:;[^,\s;]+)*;base64,[A-Za-z0-9+/=_-]+",
            "[binary payload omitted from persistent dialogue memory]",
            value,
        )
    return value


async def execute(
    user_id: str,
    chat_id: Any = None,
    text: str = "",
    *,
    internal_text: str = "",
    display_language: str = "auto",
    flow_id: str = "",
    conversation_id: str = "",
    dialog_id: str = "",
    message_id: str = "",
    resume_message_id: str = "",
    interpretation_id: str = "",
    visual_context: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    file_inputs: list[dict[str, Any]] | None = None,
    file_contents: list[dict[str, Any]] | None = None,
    translation: dict[str, Any] | None = None,
    message_created_at: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    pipeline_started = time.perf_counter()
    progress_sink = kwargs.get("progress_sink") if callable(kwargs.get("progress_sink")) else None
    uid = _text(user_id)
    original = _text(text)
    current_text = _text(internal_text or original)
    if not uid:
        raise ValueError("USER_ID_REQUIRED")
    file_inputs = [
        dict(item)
        for item in (file_inputs or [])
        if isinstance(item, dict)
        and _text(item.get("file_data"))
    ]
    file_contents = [
        dict(item)
        for item in (file_contents or [])
        if isinstance(item, dict) and _text(item.get("content"))
    ]
    visual_context = [dict(item) for item in (visual_context or []) if isinstance(item, dict)]
    attachments = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
    if not current_text and not visual_context and not file_inputs and not file_contents:
        raise ValueError("EMPTY_REQUEST")

    # Processor owns DB bootstrap; harmless and idempotent after the first call.
    db_started = time.perf_counter()
    init_db()
    _apr_timing_log("db_bootstrap", db_started, user_key=_apr_diag_ref(uid))

    require_auth = str(os.getenv("APRIL_REQUIRE_AUTH", "1")).lower() not in {"0", "false", "no"}
    auth_started = time.perf_counter()
    if require_auth and not is_authenticated_user(uid):
        raise ValueError("AUTHENTICATED_USER_REQUIRED")
    _apr_timing_log("auth_check", auth_started, user_key=_apr_diag_ref(uid), required=require_auth)

    identity_started = time.perf_counter()
    payload_identity = {
        "dialog_id": dialog_id or conversation_id,
        "conversation_id": conversation_id or dialog_id,
        "message_id": message_id,
        "flow_id": flow_id,
        "interpretation_id": interpretation_id,
    }
    identity = resolve_dialog_identity(
        payload_identity,
        user_id=uid,
        flow_id=flow_id,
    )
    identity["interpretation_id"] = (
        _text(interpretation_id)
        or build_interpretation_identity(
            april_id=identity["user_id"],
            conversation_id=identity["conversation_id"],
            dialog_id=identity["dialog_id"],
            message_id=identity["message_id"],
            flow_id=identity["flow_id"],
        )["interpretation_id"]
    )
    # Bind the authenticated client's display name to the canonical identity
    # BEFORE Interpretation is built, so Provider receives it in
    # AUTHENTICATED_IDENTITY (not only in the later local interpretation object).
    user_display_name = _text(kwargs.get("user_display_name"))[:80]
    if user_display_name:
        identity["display_name"] = user_display_name
    _apr_timing_log(
        "identity_bind", identity_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        flow_key=_apr_diag_ref(identity.get("flow_id")),
    )

    def _emit_image_workflow_stage(stage: str) -> None:
        """Publish UI-only progress for Premium image edits; never affects routing."""
        if not progress_sink:
            return
        try:
            progress_sink({
                "type": "workflow_stage",
                "stage": stage,
                "render_type": "image",
                "message_id": identity["message_id"],
                "flow_id": identity["flow_id"],
            })
        except Exception:
            # A disconnected client must not interrupt image editing or persistence.
            pass

    def _emit_video_workflow_stage(stage: str) -> None:
        """Publish progress for Premium video analysis/generation on this same turn."""
        if not progress_sink:
            return
        try:
            progress_sink({
                "type": "workflow_stage",
                "stage": stage,
                "render_type": "video",
                "message_id": identity["message_id"],
                "flow_id": identity["flow_id"],
            })
        except Exception:
            # A disconnected Web client must not interrupt analysis or persistence.
            pass

    if any(_text(item.get("kind")).lower() == "video" for item in attachments):
        _emit_video_workflow_stage("analyzing")

    # First infer the overall semantic direction, intent, time scope and memory
    # need; only then split the request into ordered questions. The classifier is
    # local/deterministic and does not add an API call or replace the existing splitter.
    memory_started = time.perf_counter()
    semantic_started = time.perf_counter()
    semantic_interpretation = interpret_request_semantics(original or current_text)
    _apr_timing_log(
        "semantic_preinterpretation", semantic_started,
        user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        semantic_intent=semantic_interpretation.get("primary_intent"),
        search_direction=semantic_interpretation.get("direction"),
        time_scope=semantic_interpretation.get("time_scope"),
        topic_reference=semantic_interpretation.get("topic_reference"),
        requires_memory=bool(semantic_interpretation.get("requires_memory")),
        history_request=bool(semantic_interpretation.get("history_request")),
        intent_score=semantic_interpretation.get("intent_score"),
        intent_features=semantic_interpretation.get("features"),
        reason=semantic_interpretation.get("reason"),
    )
    question_sequence = build_question_sequence(
        original or current_text, parent_interpretation=semantic_interpretation
    )
    normalized_semantics = interpret_request_semantics(current_text)
    normalized_sequence = build_question_sequence(
        current_text, parent_interpretation=normalized_semantics
    )
    # Normalize video generation before task decomposition is logged or searched.
    # A duration/style clause belongs to the same C_VIDEO render operation.
    video_plan = _classify_video_request(original or current_text, attachments)
    if _text(video_plan.get("action")).lower() in {"generate", "edit"}:
        question_sequence = _apply_video_intent_contract(
            {}, video_plan, question_sequence, original or current_text,
        )
        normalized_sequence = question_sequence
    _apr_timing_log(
        "question_decomposition_result",
        user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        question_count=len(question_sequence),
        questions=[{
            "step_index": item.get("step_index"),
            "request_key": _apr_diag_ref(item.get("request")),
            "semantic_intent": item.get("semantic_intent"),
            "output_types": item.get("output_types", ["text"]),
            "search_direction": item.get("search_direction"),
            "time_scope": item.get("time_scope"),
            "history_request": bool(item.get("history_request")),
            "reason": item.get("semantic_reason"),
        } for item in question_sequence],
    )
    has_voice_input = any(_text(item.get("kind")).lower() == "voice" for item in attachments)
    search_kwargs = {
        "dialog_id": identity["dialog_id"],
        "conversation_id": identity["conversation_id"],
        # Only set by a deliberate History-card click; this is a one-turn anchor.
        "resume_message_id": _text(resume_message_id),
        "limit": 12,
        "has_image": bool(visual_context),
        "has_file": bool(file_inputs or file_contents),
        "has_voice": has_voice_input,
    }
    question_contexts: list[dict[str, Any]] = []

    if len(question_sequence) <= 1:
        single_semantics = {
            "schema": "april_request_semantics_v1",
            "primary_intent": semantic_interpretation.get("primary_intent"),
            "direction": semantic_interpretation.get("direction"),
            "time_scope": semantic_interpretation.get("time_scope"),
            "topic_reference": semantic_interpretation.get("topic_reference"),
            "requires_memory": semantic_interpretation.get("requires_memory"),
            "history_request": semantic_interpretation.get("history_request"),
            "dialogue_history_intent_kind": semantic_interpretation.get("dialogue_history_intent_kind", ""),
            "dialogue_retrieval_plan": dict(semantic_interpretation.get("dialogue_retrieval_plan") or {}),
            "dialogue_profile_request": bool(semantic_interpretation.get("dialogue_profile_request")),
            "history_inventory_request": semantic_interpretation.get("history_inventory_request"),
            "has_explicit_time_window": semantic_interpretation.get("has_explicit_time_window"),
            "time_window": semantic_interpretation.get("time_window") or {},
            "requested_topic_count": semantic_interpretation.get("requested_topic_count"),
            "minimum_topic_count": semantic_interpretation.get("minimum_topic_count"),
            "search_scope": semantic_interpretation.get("search_scope"),
            "relation_hint": semantic_interpretation.get("relation_hint"),
            "explicit_topic_switch": bool(semantic_interpretation.get("explicit_topic_switch")),
            "explicit_topic_introduction": bool(semantic_interpretation.get("explicit_topic_introduction")),
            "explicit_topic_closure": bool(semantic_interpretation.get("explicit_topic_closure")),
            "saved_artifact_followup_kind": semantic_interpretation.get("saved_artifact_followup_kind", ""),
            "routing_policy": semantic_interpretation.get("routing_policy", {}),
            "reason": semantic_interpretation.get("reason"),
            "speech_act": semantic_interpretation.get("speech_act"),
            "communicative_act": semantic_interpretation.get("communicative_act"),
            "pragmatic_intent": semantic_interpretation.get("pragmatic_intent"),
            "message_function": semantic_interpretation.get("message_function"),
            "pragmatic_features": semantic_interpretation.get("pragmatic_features", {}),
            "tone": semantic_interpretation.get("tone", "NEUTRAL"),
            "recommended_response_action": semantic_interpretation.get("recommended_response_action", "ANSWER_NORMALLY"),
            "features": semantic_interpretation.get("features", {}),
            "context_signature": semantic_interpretation.get("context_signature", {}),
        }
        # Every authenticated Premium request, regardless of intent or modality,
        # reaches the same canonical State Manager. Semantic labels guide relevance
        # arbitration but never disable history/hot-branch inspection.
        # Every authenticated Premium request runs the canonical dialogue-memory
        # search. The manager evaluates current branch, retained history and artifacts
        # for relevance; no modality or task type is allowed to bypass interpretation.
        dialogue_context = await asyncio.to_thread(
            prepare_dialogue_context,
            uid, current_text, query_interpretation=single_semantics, **search_kwargs
        )
        if question_sequence:
            question_sequence[0]["dialogue_search"] = _compact_question_search(
                dialogue_context, current_text, single_semantics
            )
        _apr_timing_log(
            "request_question_search", memory_started,
            user_key=_apr_diag_ref(uid),
            dialog_key=_apr_diag_ref(identity.get("dialog_id")),
            message_key=_apr_diag_ref(identity.get("message_id")),
            step_index=question_sequence[0].get("step_index") if question_sequence else 1,
            query_key=_apr_diag_ref(current_text),
            semantic_intent=single_semantics.get("primary_intent"),
            search_direction=single_semantics.get("direction"),
            history_request=bool(dialogue_context.get("history_request")),
            relation=dialogue_context.get("relation"),
            candidates=len(dialogue_context.get("candidates") or []),
            selected_pairs=len(dialogue_context.get("selected_pairs") or []),
            topic_index_count=len(dialogue_context.get("topic_index") or []),
            status="ok",
        )
    else:
        current_request_subject_context: dict[str, Any] | None = None
        parent_repair_turn = bool(
            semantic_interpretation.get("active_branch_repair")
            or (semantic_interpretation.get("pragmatic_features") or {}).get("active_branch_repair")
            or (semantic_interpretation.get("features") or {}).get("active_branch_repair")
        )
        parent_active_topic_turn = bool(
            semantic_interpretation.get("primary_intent") in {"TOPIC_CONTINUATION", "PREVIOUS_ANSWER_FOLLOWUP"}
            and semantic_interpretation.get("requires_memory")
            and not semantic_interpretation.get("history_request")
            and not semantic_interpretation.get("explicit_topic_switch")
            and _text(semantic_interpretation.get("topic_reference")).upper() in {
                "PREVIOUS_OR_ACTIVE_TOPIC", "PREVIOUS_ASSISTANT_ANSWER", "TOPIC_FRAGMENT"
            }
            and not _text(resume_message_id)
        )
        # Every root clause goes through the canonical interpreter and State Manager.
        # A dependent child may reuse a context already selected for its parent, but
        # there is no NEW-topic or modality-based path that manufactures an empty
        # dialogue context instead of searching the authenticated user's history.
        # Keep whole-turn meaning alongside each decomposed clause. Search and work-branch
        # compatibility must see that "continue about Newton; tell me facts" is one
        # text-information request, not a command to resume an older image-editing task.
        parent_request_text = _text(current_text)[:4000]
        parent_requested_outputs = sorted({
            _text(output).lower()
            for item in question_sequence if isinstance(item, dict)
            for output in (item.get("output_types") or [])
            if _text(output)
        }) or ["text"]
        # Use the same original-language clause that was classified. Equal list lengths
        # do not guarantee that separately split normalized text is aligned item by item.
        for index, question_item in enumerate(question_sequence):
            search_query = _text(question_item.get("request")) or (
                _text(normalized_sequence[index].get("request"))
                if index < len(normalized_sequence) else _text(current_text)
            )
            try:
                inherits_subject = bool(question_item.get("inherits_current_request_subject"))
                task_semantics = {
                    "schema": "april_request_semantics_v1",
                    "primary_intent": question_item.get("semantic_intent", "NEW_INFORMATION"),
                    "direction": question_item.get("search_direction", "ANSWER_NEW_REQUEST"),
                    "time_scope": question_item.get("time_scope", "UNSPECIFIED"),
                    "topic_reference": question_item.get("topic_reference", "UNSPECIFIED"),
                    "requires_memory": False if inherits_subject else question_item.get("requires_memory", False),
                    "history_request": False if inherits_subject else question_item.get("history_request", False),
                    "history_inventory_request": False if inherits_subject else question_item.get("history_request", False),
                    "has_explicit_time_window": bool(question_item.get("has_explicit_time_window")),
                    "time_window": question_item.get("time_window") if isinstance(question_item.get("time_window"), dict) else {},
                    "requested_topic_count": question_item.get("requested_topic_count"),
                    "minimum_topic_count": question_item.get("minimum_topic_count"),
                    "search_scope": "CURRENT_REQUEST_SUBJECT" if inherits_subject else ("ALL_DIALOGUE_HISTORY" if question_item.get("history_request") else (
                        "TOPIC_OR_ACTIVE_CONTEXT" if question_item.get("requires_memory") else "CURRENT_DIALOGUE"
                    )),
                    "relation_hint": "NEW" if inherits_subject else ("HISTORY_LOOKUP" if question_item.get("history_request") else "CONTINUE" if question_item.get("requires_memory") else "NEW"),
                    "reason": "pronoun_inherits_subject_from_current_request" if inherits_subject else question_item.get("semantic_reason", ""),
                    "explicit_topic_switch": bool(question_item.get("explicit_topic_switch")),
                    "explicit_topic_introduction": bool(question_item.get("explicit_topic_introduction")),
                    "explicit_topic_closure": bool(question_item.get("explicit_topic_closure")),
                    "saved_artifact_followup_kind": question_item.get("saved_artifact_followup_kind", ""),
                    "routing_policy": question_item.get("routing_policy") or semantic_interpretation.get("routing_policy", {}),
                    "active_branch_repair": bool(question_item.get("active_branch_repair")),
                    "previous_answer_reference": bool(question_item.get("previous_answer_reference")),
                    "factual_verification_request": bool(question_item.get("factual_verification_request")),
                    "speech_act": question_item.get("speech_act") or (semantic_interpretation.get("speech_act") if index == 0 else ""),
                    "communicative_act": question_item.get("communicative_act") or (semantic_interpretation.get("communicative_act") if index == 0 else ""),
                    "pragmatic_intent": question_item.get("pragmatic_intent") or (semantic_interpretation.get("pragmatic_intent") if index == 0 else ""),
                    "message_function": question_item.get("message_function") or (semantic_interpretation.get("message_function") if index == 0 else ""),
                    "pragmatic_features": question_item.get("pragmatic_features") or (semantic_interpretation.get("pragmatic_features", {}) if index == 0 else {}),
                    "tone": question_item.get("tone") or (semantic_interpretation.get("tone", "NEUTRAL") if index == 0 else "NEUTRAL"),
                    "recommended_response_action": question_item.get("recommended_response_action") or (semantic_interpretation.get("recommended_response_action", "ANSWER_NORMALLY") if index == 0 else "ANSWER_NORMALLY"),
                    "features": question_item.get("features", {}),
                    "context_signature": question_item.get("context_signature", {}),
                    "parent_context_dependency": bool(question_item.get("parent_context_dependency")),
                    "parent_intent": question_item.get("parent_intent", ""),
                    "requested_outputs": list(question_item.get("output_types") or ["text"]),
                    "parent_request_text": parent_request_text,
                    "parent_requested_outputs": parent_requested_outputs,
                    "inherits_current_request_subject": inherits_subject,
                }
                reuse_parent_branch_context = bool(
                    index > 0
                    and parent_repair_turn
                    and current_request_subject_context
                    and _text(current_request_subject_context.get("relation")).upper() == "CONTINUE"
                    and bool(task_semantics.get("active_branch_repair") or (task_semantics.get("pragmatic_features") or {}).get("active_branch_repair"))
                    and not task_semantics.get("explicit_topic_switch")
                )
                # Reuse a confirmed source only for a clause that actually depends
                # on its parent. A separate self-contained task must still run its
                # own hot-branch -> all-history -> new-topic arbitration; otherwise
                # an older matched topic could leak into an unrelated later clause.
                _parent_relation = _text((current_request_subject_context or {}).get("relation")).upper()
                _parent_has_selected_history = bool((current_request_subject_context or {}).get("contextual_history_match"))
                _item_features = question_item.get("features") if isinstance(question_item.get("features"), dict) else {}
                child_depends_on_parent = bool(
                    inherits_subject
                    or question_item.get("parent_context_dependency")
                    or question_item.get("requires_memory")
                    or question_item.get("previous_answer_reference")
                    or question_item.get("active_branch_repair")
                    or _text(question_item.get("topic_reference")).upper() in {
                        "PREVIOUS_OR_ACTIVE_TOPIC", "PREVIOUS_ASSISTANT_ANSWER", "TOPIC_FRAGMENT"
                    }
                    or _item_features.get("context_dependent_question")
                    or _item_features.get("context_dependent_reaction")
                    or _item_features.get("answer_followup")
                    or _item_features.get("topic_reference_fragment")
                )
                reuse_parent_topic_context = bool(
                    index > 0
                    and current_request_subject_context
                    and child_depends_on_parent
                    and (
                        (parent_active_topic_turn and _parent_relation == "CONTINUE")
                        or _parent_relation == "CONTINUE"
                        or _parent_has_selected_history
                    )
                    and not question_item.get("introduces_current_request_subject")
                    and not question_item.get("explicit_topic_switch")
                )
                use_current_turn_context = bool(inherits_subject and current_request_subject_context)
                if reuse_parent_branch_context or reuse_parent_topic_context:
                    # The source pair, topic anchor and asset provenance are shared;
                    # the ordered REQUEST_SEQUENCE still preserves every subtask for
                    # the model, but memory is resolved once per coherent user turn.
                    task_context = dict(current_request_subject_context)
                    task_search = _compact_question_search(task_context, search_query, task_semantics)
                    task_search["reused_parent_branch_context"] = bool(reuse_parent_branch_context)
                    task_search["reused_parent_topic_context"] = bool(reuse_parent_topic_context)
                    task_search["reason"] = (
                        "parent_active_branch_context_reuse" if reuse_parent_branch_context
                        else "parent_active_topic_context_reuse"
                    )
                elif use_current_turn_context:
                    # This is not a memory bypass: the parent clause already completed
                    # the full canonical search, and this child explicitly inherits its
                    # subject. Reuse that result while keeping the child's own output
                    # contract and ordered render task.
                    active_subject = _text(
                        (current_request_subject_context or {}).get("active_topic") or search_query
                    )[:140]
                    task_context = dict(current_request_subject_context or {})
                    task_context["active_topic"] = active_subject
                    task_search = _compact_question_search(task_context, search_query, task_semantics)
                    task_search["inherits_current_request_subject"] = True
                    task_search["reason"] = "current_request_subject_inheritance"
                else:
                    task_context = await asyncio.to_thread(
                        prepare_dialogue_context,
                        uid, search_query, query_interpretation=task_semantics, **search_kwargs
                    )
                    if index == 0 and not question_item.get("explicit_topic_switch") and (
                        _text(task_context.get("relation")).upper() == "CONTINUE"
                        or bool(task_context.get("contextual_history_match"))
                    ):
                        # Keep the first confirmed branch/history source as the parent
                        # for pronoun-based or action-only clauses later in this turn.
                        current_request_subject_context = task_context
                    if question_item.get("introduces_current_request_subject"):
                        # Bind dependent substeps to the first subject clause; do not
                        # search independently for anaphoric or evaluative fragments.
                        if _text(task_context.get("relation")).upper() == "NEW":
                            task_context["active_topic"] = search_query[:140]
                        current_request_subject_context = task_context
                    task_search = _compact_question_search(task_context, search_query, task_semantics)
                    if inherits_subject:
                        task_search["inherits_current_request_subject"] = True
            except Exception as exc:
                # A task-search failure must not discard the whole user request.
                # Keep order/identity and allow other tasks to proceed independently.
                task_context = {}
                task_search = {
                    "status": "search_error",
                    "relation": "NEW",
                    "confidence": 0.0,
                    "reason": type(exc).__name__,
                    "topic": "",
                    "anchor": {},
                    "selected_section": {},
                    "selected_pairs": [],
                    "clarification_needed": False,
                    "clarification_prompt": "",
                    "clarification_options": [],
                }
            # State Manager returns its contextual interpretation alongside the
            # chosen branch. Adopt it before the self-contained-new safeguard; this
            # keeps a correction/reframe linked to April's answer while a genuinely
            # independent clause still follows the clean-topic path.
            task_effective_semantics = task_context.get("effective_interpretation") if isinstance(task_context, dict) else None
            task_relation = _text(task_context.get("relation") or task_search.get("relation")).upper()
            task_semantics = _reconcile_with_state_manager_semantics(
                task_semantics, task_effective_semantics,
                relation=task_relation, selected_pairs=task_context.get("selected_pairs") if isinstance(task_context, dict) else None,
                state_manager_context=task_context,
            )
            question_item.update({
                "semantic_intent": task_semantics.get("primary_intent", question_item.get("semantic_intent")),
                "search_direction": task_semantics.get("direction", question_item.get("search_direction")),
                "topic_reference": task_semantics.get("topic_reference", question_item.get("topic_reference")),
                "requires_memory": bool(task_semantics.get("requires_memory")),
                "previous_answer_reference": bool(task_semantics.get("previous_answer_reference")),
                "active_branch_repair": bool(task_semantics.get("active_branch_repair")),
                "features": task_semantics.get("features", question_item.get("features", {})),
                "pragmatic_features": task_semantics.get("pragmatic_features", question_item.get("pragmatic_features", {})),
            })
            if task_semantics.get("state_manager_semantics_adopted"):
                task_search = dict(task_search)
                task_search["relation"] = task_relation
                task_search["state_manager_semantics_adopted"] = True
                question_item["dialogue_search"] = task_search
            # Interpretation is authoritative for whether the current task actually
            # depends on older dialogue. State Manager may surface a plausible
            # historical candidate for a self-contained request; that candidate is
            # not permission to attach the old branch to the model prompt.
            task_is_self_contained_new = bool(
                _text(task_semantics.get("primary_intent")).upper() == "NEW_INFORMATION"
                and not task_semantics.get("requires_memory")
                and not task_semantics.get("history_request")
                and not task_semantics.get("previous_answer_reference")
                and not task_semantics.get("active_branch_repair")
                and not task_semantics.get("explicit_topic_switch")
            )
            if task_is_self_contained_new and _text(task_context.get("relation")).upper() == "CONTINUE":
                task_context = dict(task_context)
                task_context.update({
                    "relation": "NEW",
                    "relation_confidence": 0.0,
                    "reason": "self_contained_semantic_request_overrides_stale_history_candidate",
                    "selected_pairs": [],
                    "selected_section": {},
                    "topic_index": [],
                    "history_topics": [],
                    "anchor": {},
                    "active_branch": {},
                    "active_work_branch": {},
                    "hot_work_followup": False,
                    "contextual_history_match": False,
                    "history_request": False,
                    "topic_context": {},
                    "topic_context_expansion": {},
                    "continuation_context": [],
                    "search": {"relation": "NEW", "total_pairs": 0, "candidate_count": 0},
                })
                task_search = _compact_question_search(task_context, search_query, task_semantics)
                task_search["semantic_route_override"] = "NEW_SELF_CONTAINED_REQUEST"
                if index == 0:
                    current_request_subject_context = None
            question_item["dialogue_search"] = task_search
            question_item["search_query"] = search_query[:500]
            question_contexts.append(task_context)
            _apr_timing_log(
                "request_question_search", memory_started,
                user_key=_apr_diag_ref(uid),
                dialog_key=_apr_diag_ref(identity.get("dialog_id")),
                message_key=_apr_diag_ref(identity.get("message_id")),
                step_index=question_item.get("step_index"),
                query_key=_apr_diag_ref(search_query),
                relation=task_search.get("relation"),
                candidates=len(task_context.get("candidates") or []) if isinstance(task_context, dict) else 0,
                selected_pairs=len(task_context.get("selected_pairs") or []) if isinstance(task_context, dict) else 0,
                clarification_needed=bool(task_search.get("clarification_needed")),
                status=task_search.get("status"),
                context_source=(
                    "parent_context_reused" if (
                        task_search.get("reused_parent_branch_context")
                        or task_search.get("reused_parent_topic_context")
                    )
                    else "current_request_subject" if question_item.get("inherits_current_request_subject")
                    else "dialogue_memory"
                ),
                semantic_intent=task_semantics.get("primary_intent"),
                search_direction=task_semantics.get("direction"),
                active_branch_repair=bool(task_semantics.get("active_branch_repair") or (task_semantics.get("pragmatic_features") or {}).get("active_branch_repair")),
                previous_answer_reference=bool(task_semantics.get("previous_answer_reference") or (task_semantics.get("pragmatic_features") or {}).get("previous_answer_reference")),
                history_request=bool(task_context.get("history_request")) if isinstance(task_context, dict) else False,
                topic_index_count=len(task_context.get("topic_index") or []) if isinstance(task_context, dict) else 0,
            )

        # Preserve the first ordered task as the default anchor, but do not let it
        # erase a strongly confirmed active-branch continuation discovered by a later
        # dependent clause. Every candidate still has to be grounded in this user's
        # saved pair(s), explicitly classified CONTINUE, and free of a topic-switch
        # marker; a loose lexical/history match is never enough.
        dialogue_context = dict(question_contexts[0] if question_contexts else {})
        parent_semantic_intent = _text(semantic_interpretation.get("primary_intent")).upper()
        parent_topic_reference = _text(semantic_interpretation.get("topic_reference")).upper()
        parent_features = semantic_interpretation.get("pragmatic_features") if isinstance(semantic_interpretation.get("pragmatic_features"), dict) else {}
        parent_history_recall = bool(
            semantic_interpretation.get("history_request")
            or parent_semantic_intent in {"HISTORY_RECALL", "HISTORY_SUMMARY", "DIALOGUE_HISTORY"}
        )
        parent_continuation_signal = (not parent_history_recall) and bool(
            parent_active_topic_turn or parent_repair_turn
            or parent_semantic_intent in {"TOPIC_CONTINUATION", "PREVIOUS_ANSWER_FOLLOWUP", "ACTIVE_BRANCH_REPAIR"}
            or semantic_interpretation.get("requires_memory")
            or semantic_interpretation.get("previous_answer_reference")
            or parent_features.get("context_dependent_question")
            or parent_features.get("context_dependent_reaction")
            or parent_features.get("answer_followup")
        ) and not bool(semantic_interpretation.get("explicit_topic_switch"))
        continuation_candidates: list[tuple[tuple[int, float, int, int], int, dict[str, Any]]] = []
        if parent_continuation_signal:
            for task_index, (task_item, task_context) in enumerate(zip(question_sequence, question_contexts)):
                if not isinstance(task_context, dict) or not isinstance(task_item, dict):
                    continue
                task_search = task_item.get("dialogue_search") if isinstance(task_item.get("dialogue_search"), dict) else {}
                task_intent = _text(task_item.get("semantic_intent")).upper()
                task_topic_reference = _text(task_item.get("topic_reference")).upper()
                task_features = task_item.get("pragmatic_features") if isinstance(task_item.get("pragmatic_features"), dict) else {}
                explicit_switch = bool(task_item.get("explicit_topic_switch") or task_context.get("explicit_topic_switch"))
                saved_pairs = task_context.get("selected_pairs") or task_search.get("selected_pairs") or []
                dependent = bool(
                    task_intent in {"TOPIC_CONTINUATION", "PREVIOUS_ANSWER_FOLLOWUP", "ACTIVE_BRANCH_REPAIR"}
                    or task_item.get("requires_memory")
                    or task_item.get("previous_answer_reference")
                    or task_item.get("active_branch_repair")
                    or task_topic_reference in {"PREVIOUS_OR_ACTIVE_TOPIC", "PREVIOUS_ASSISTANT_ANSWER", "TOPIC_FRAGMENT", "ACTIVE_TOPIC"}
                    or task_features.get("context_dependent_question")
                    or task_features.get("context_dependent_reaction")
                    or task_features.get("answer_followup")
                    or task_search.get("reused_parent_branch_context")
                    or task_search.get("reused_parent_topic_context")
                )
                if explicit_switch or not dependent or not saved_pairs:
                    continue
                if _text(task_context.get("relation") or task_search.get("relation")).upper() != "CONTINUE":
                    continue
                reason = _text(task_context.get("reason") or task_search.get("reason")).lower()
                strong_route = int(any(marker in reason for marker in (
                    "semantic_active_branch_intent", "active_branch_repair", "same_dialog_topic_branch_context",
                    "parent_active_branch_context_reuse", "parent_active_topic_context_reuse",
                )))
                try:
                    confidence = float(task_context.get("relation_confidence") or task_search.get("confidence") or 0.0)
                except (TypeError, ValueError, OverflowError):
                    confidence = 0.0
                key = (strong_route, confidence, min(len(saved_pairs), 5), -task_index)
                continuation_candidates.append((key, task_index, task_context))
        selected_continuation_step = None
        if continuation_candidates:
            continuation_candidates.sort(key=lambda candidate: candidate[0], reverse=True)
            _, selected_continuation_step, selected_continuation_context = continuation_candidates[0]
            dialogue_context = dict(selected_continuation_context)
        _apr_timing_log(
            "multi_question_context_arbitration",
            None,
            parent_continuation_signal=parent_continuation_signal,
            parent_history_recall=parent_history_recall,
            continuation_candidate_count=len(continuation_candidates),
            selected_continuation_step=(question_sequence[selected_continuation_step].get("step_index") if selected_continuation_step is not None and selected_continuation_step < len(question_sequence) else None),
            selected_context_reason=_text(dialogue_context.get("reason")),
            selected_relation=_text(dialogue_context.get("relation")),
            selected_pairs=len(dialogue_context.get("selected_pairs") or []),
        )
        # Keep the legacy first-question anchor, but do not lose history topics when
        # a history-recall item appears later in a compound request.
        history_context = next((ctx for ctx in question_contexts if isinstance(ctx, dict) and ctx.get("history_request")), None)
        if history_context:
            dialogue_context["history_available_for_request"] = True
            dialogue_context["history_request"] = True
            dialogue_context["history_topics"] = list(history_context.get("history_topics") or [])
            dialogue_context["topic_index"] = list(history_context.get("topic_index") or dialogue_context.get("topic_index") or [])
            dialogue_context["known_topic_count"] = max(
                int(dialogue_context.get("known_topic_count") or 0),
                int(history_context.get("known_topic_count") or 0),
            )
            dialogue_context["requested_topic_count"] = int(history_context.get("requested_topic_count") or 10)
            dialogue_context["minimum_topic_count"] = int(history_context.get("minimum_topic_count") or 5)
            dialogue_context["time_window"] = dict(history_context.get("time_window") or {})
            dialogue_context["time_filter"] = dict(history_context.get("time_filter") or {})
            dialogue_context["topic_table_markdown"] = _text(history_context.get("topic_table_markdown") or dialogue_context.get("topic_table_markdown"))
        if not dialogue_context:
            # Do not fall back to a whole-message retrieval if one per-question
            # search failed. That could accidentally replace the first task's
            # relation with a mixed CONTINUE/NEW decision. Keep the canonical
            # request alive with an empty, correctly-shaped memory context.
            dialogue_context = {
                "window_hours": 24,
                "relation": "NEW",
                "relation_confidence": 0.0,
                "reason": "per_question_search_unavailable",
                "active_topic": _text(question_sequence[0].get("request")) if question_sequence else current_text,
                "selected_pairs": [],
                "candidates": [],
                "history_topics": [],
                "topic_index": [],
                "known_topic_count": 0,
                "history_request": False,
                "requested_topic_count": 10,
                "minimum_topic_count": 5,
                "time_window": {},
                "time_filter": {},
                "topic_table_markdown": "",
                "anchor": {},
                "selected_section": {},
                "clarification_needed": False,
                "clarification_prompt": "",
                "pending_clarification": {},
                "clarification_resolution": {},
                "search": {"relation": "NEW", "total_pairs": 0, "candidate_count": 0},
            }
        # A local stop for one ambiguous subtask would hide every other task. In a
        # compound request, pass the ambiguity within its task entry so Provider can
        # answer the clear tasks and ask only about the unresolved part.
        dialogue_context["clarification_needed"] = False
        dialogue_context["clarification_prompt"] = ""
        dialogue_context["pending_clarification"] = {}
        dialogue_context["request_sequence_count"] = len(question_sequence)

    # One canonical semantic state for this turn: State Manager's effective
    # interpretation (built from the authenticated recent USER↔APRIL exchanges)
    # must flow into self-audit, transition analysis, Interpretation and Provider.
    # Previously only dialogue_context.relation changed; the parent semantics and
    # task sequence remained NEW_INFORMATION, so all later rooms saw contradictory
    # instructions for the same message.
    if len(question_sequence) == 1:
        _effective_semantics = dialogue_context.get("effective_interpretation") if isinstance(dialogue_context, dict) else None
        _reconciled = _reconcile_with_state_manager_semantics(
            semantic_interpretation, _effective_semantics,
            relation=_text(dialogue_context.get("relation")),
            selected_pairs=dialogue_context.get("selected_pairs"),
            state_manager_context=dialogue_context,
        )
        if _reconciled.get("state_manager_semantics_adopted"):
            _raw_intent = _text(semantic_interpretation.get("primary_intent"))
            semantic_interpretation = _reconciled
            _apply_reconciled_semantics_to_sequence_item(question_sequence[0], semantic_interpretation, "CONTINUE")
            dialogue_context["effective_interpretation"] = deepcopy(semantic_interpretation)
            _apr_timing_log(
                "semantic_context_reconciled", None,
                raw_intent=_raw_intent,
                effective_intent=_text(semantic_interpretation.get("primary_intent")),
                relation=_text(dialogue_context.get("relation")).upper(),
                matched_message_key=_apr_diag_ref(semantic_interpretation.get("state_manager_matched_message_id")),
                reason=_text(semantic_interpretation.get("state_manager_reason") or semantic_interpretation.get("reason")),
                output_types=question_sequence[0].get("output_types", ["text"]),
            )
    # Synchronous local pre-response self-audit: a strong semantic signal that the
    # user is correcting, extending, or referring to April's latest answer may
    # restore that exact active branch when State Manager returned NEW with no pair.
    # This is deliberately not based on topic-word presence or loose similarity.
    semantic_features = semantic_interpretation.get("features") if isinstance(semantic_interpretation.get("features"), dict) else {}
    pragmatic_features = semantic_interpretation.get("pragmatic_features") if isinstance(semantic_interpretation.get("pragmatic_features"), dict) else {}
    latest_exchange_analysis = semantic_interpretation.get("latest_exchange_analysis") if isinstance(semantic_interpretation.get("latest_exchange_analysis"), dict) else {}
    explicit_topic_switch = bool(
        semantic_interpretation.get("explicit_topic_switch")
        or semantic_features.get("explicit_topic_switch")
    )
    explicit_previous_answer_action = bool(
        semantic_interpretation.get("previous_answer_reference")
        or semantic_interpretation.get("active_branch_repair")
        or semantic_features.get("previous_answer_reference")
        or semantic_features.get("active_branch_repair")
        or semantic_features.get("explicit_previous_answer_correction")
        or semantic_features.get("answer_followup")
        or semantic_features.get("continuation_action")
        or pragmatic_features.get("previous_answer_reference")
        or pragmatic_features.get("active_branch_repair")
        or pragmatic_features.get("explicit_previous_answer_correction")
        or pragmatic_features.get("context_dependent_reaction")
    )
    latest_assistant_anchor = dialogue_context.get("latest_assistant_anchor") if isinstance(dialogue_context.get("latest_assistant_anchor"), dict) else {}
    latest_anchor_id = _text(latest_assistant_anchor.get("message_id") or latest_assistant_anchor.get("source_message_id"))[:120]
    existing_selected_pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
    if (
        len(question_sequence) == 1
        and _text(dialogue_context.get("relation")).upper() != "CONTINUE"
        and not dialogue_context.get("history_request")
        and not explicit_topic_switch
        and explicit_previous_answer_action
        and not latest_exchange_analysis.get("artifact_history_reactivation")
        and latest_anchor_id
        and latest_assistant_anchor.get("same_dialog", True) is not False
        and not existing_selected_pairs
    ):
        dialogue_context["relation"] = "CONTINUE"
        dialogue_context["reason"] = "pre_response_latest_answer_self_audit"
        dialogue_context["selected_pairs"] = [latest_assistant_anchor]
        dialogue_context["anchor"] = latest_assistant_anchor
        dialogue_context["active_branch_preserved"] = True
        semantic_interpretation["primary_intent"] = "TOPIC_CONTINUATION"
        semantic_interpretation["direction"] = "SEARCH_ACTIVE_OR_REFERENCED_TOPIC"
        semantic_interpretation["topic_reference"] = "PREVIOUS_OR_ACTIVE_TOPIC"
        semantic_interpretation["requires_memory"] = True
        semantic_interpretation["pre_response_route_reason"] = "latest_answer_semantic_action_recovered"
        dialogue_context["source_retrieval"] = {
            "method": "latest_answer_pre_response_self_audit",
            "strategy": "ACTIVE_BRANCH_SOURCE",
            "source_message_id": latest_anchor_id,
        }
        repaired_search = dict(dialogue_context.get("search") or {})
        repaired_search.update({"relation": "CONTINUE", "reason": "pre_response_latest_answer_self_audit"})
        dialogue_context["search"] = repaired_search
        # Keep the per-task sequence and the parent context in agreement. If only
        # the parent were repaired, REQUEST_SEQUENCE could still tell Provider
        # that this same turn is NEW while the dialogue card says CONTINUE.
        if question_sequence and isinstance(question_sequence[0], dict):
            first_task = question_sequence[0]
            first_task_search = dict(first_task.get("dialogue_search") or {})
            first_task_search.update({
                "relation": "CONTINUE",
                "reason": "pre_response_latest_answer_self_audit",
                "anchor_message_id": latest_anchor_id,
                "reused_parent_branch_context": True,
            })
            first_task["dialogue_search"] = first_task_search
            first_task["relation"] = "CONTINUE"
            first_task["semantic_intent"] = "TOPIC_CONTINUATION"
            first_task["search_direction"] = "SEARCH_ACTIVE_OR_REFERENCED_TOPIC"
            first_task["topic_reference"] = "PREVIOUS_OR_ACTIVE_TOPIC"
            if question_contexts:
                question_contexts[0] = dict(dialogue_context)

    _apr_timing_log(
        "pre_response_self_audit", None,
        mode="SYNCHRONOUS_LOCAL_NO_EXTRA_MODEL_CALL",
        explicit_previous_answer_action=bool(explicit_previous_answer_action),
        branch_route_override=bool(dialogue_context.get("reason") == "pre_response_latest_answer_self_audit"),
        relation=_text(dialogue_context.get("relation") or "NEW").upper(),
        task_count=max(1, len(question_sequence)),
        source_message_key=_apr_diag_ref(latest_anchor_id) if latest_anchor_id else "",
        topic_switch_protected=bool(explicit_topic_switch),
        latest_exchange_link=bool(latest_exchange_analysis.get("linked")),
        latest_exchange_reason=_text(latest_exchange_analysis.get("reason"))[:80],
        unfulfilled_image_contract=bool(latest_exchange_analysis.get("unfulfilled_image_contract")),
        visual_continuation_link=bool(latest_exchange_analysis.get("visual_continuation_link")),
        contextual_visual_revision=bool(latest_exchange_analysis.get("contextual_visual_revision")),
        assistant_output_feedback=bool(latest_exchange_analysis.get("assistant_output_feedback")),
    )

    search_result = dialogue_context.get("search") if isinstance(dialogue_context.get("search"), dict) else {}
    anchor = dialogue_context.get("anchor") if isinstance(dialogue_context.get("anchor"), dict) else {}
    selected_pairs = dialogue_context.get("selected_pairs") or []
    # Convert interpretation intent into an auditable, evidence-aware retrieval plan
    # after State Manager has completed its authenticated, read-only history search.
    dialogue_retrieval_plan = dict(semantic_interpretation.get("dialogue_retrieval_plan") or {})
    if dialogue_context.get("history_request"):
        dialogue_retrieval_plan.setdefault("version", "april_dialogue_retrieval_v1")
        dialogue_retrieval_plan.setdefault("mode", "READ_ONLY_DIALOGUE_HISTORY_INSPECTION")
        dialogue_retrieval_plan.setdefault("search_scope", "ALL_RETAINED_PREMIUM_HISTORY")
        dialogue_retrieval_plan.setdefault("operation", "READ_ONLY_ANALYSIS")
        dialogue_retrieval_plan.setdefault("side_effect_policy", "NO_USER_REQUESTED_ACTIONS_OR_ARTIFACT_MUTATIONS")
        dialogue_retrieval_plan.setdefault("answer_goal", "INSPECT_HISTORY_AND_REPORT_GROUNDED_FINDINGS")
    selected_message_ids = [
        _text(item.get("message_id"))[:120]
        for item in selected_pairs if isinstance(item, dict) and _text(item.get("message_id"))
    ][:8]
    selected_topic_ids = list(dict.fromkeys(
        _text(item.get("topic_id"))[:120]
        for item in selected_pairs if isinstance(item, dict) and _text(item.get("topic_id"))
    ))[:8]
    history_topics_for_plan = dialogue_context.get("history_topics") or dialogue_context.get("topic_index") or []
    indexed_topic_ids = list(dict.fromkeys(
        _text(item.get("topic_id"))[:120]
        for item in history_topics_for_plan if isinstance(item, dict) and _text(item.get("topic_id"))
    ))[:10]
    if isinstance(anchor, dict) and _text(anchor.get("message_id")):
        anchor_id = _text(anchor.get("message_id"))[:120]
        if anchor_id not in selected_message_ids:
            selected_message_ids.insert(0, anchor_id)
    dialogue_retrieval_plan.update({
        "evidence_status": (
            "SELECTED_HISTORY_EVIDENCE" if selected_pairs else
            "TOPIC_INDEX_ONLY" if indexed_topic_ids else
            "NO_MATCH_IN_RETAINED_WINDOW"
        ),
        "selected_pair_count": len(selected_pairs),
        "indexed_topic_count": int(dialogue_context.get("known_topic_count") or len(indexed_topic_ids) or 0),
        "selected_message_ids": selected_message_ids[:8],
        "selected_topic_ids": selected_topic_ids or indexed_topic_ids[:8],
        "read_only": bool(
            dialogue_context.get("history_request")
            or semantic_interpretation.get("dialogue_history_intent_kind") in {"RESUME_LATEST_BRANCH", "CHECK_DIALOGUE_HISTORY"}
        ),
        "external_actions_allowed": not bool(
            dialogue_context.get("history_request")
            or semantic_interpretation.get("dialogue_history_intent_kind") in {"RESUME_LATEST_BRANCH", "CHECK_DIALOGUE_HISTORY"}
        ),
        "artifact_mutations_allowed": not bool(
            dialogue_context.get("history_request")
            or semantic_interpretation.get("dialogue_history_intent_kind") in {"RESUME_LATEST_BRANCH", "CHECK_DIALOGUE_HISTORY"}
        ),
        "avoid_cross_topic_injection": True,
        "do_not_invent_missing_history": True,
        "search_stage": _text(search_result.get("search_stage") or ("HISTORY_FALLBACK_AFTER_ACTIVE_BRANCH_MISS" if dialogue_context.get("history_request") and semantic_interpretation.get("dialogue_history_intent_kind") == "RESUME_LATEST_BRANCH" else "HISTORY_LOOKUP" if dialogue_context.get("history_request") else "ACTIVE_BRANCH_OR_CURRENT_CONTEXT")),
        "actual_search_scope": "ALL_RETAINED_PREMIUM_HISTORY" if dialogue_context.get("history_request") else "ACTIVE_DIALOGUE_OR_SELECTED_BRANCH",
    })
    semantic_interpretation["dialogue_retrieval_plan"] = dialogue_retrieval_plan
    _apr_timing_log(
        "dialogue_context_ready", memory_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        relation=dialogue_context.get("relation"), reason=dialogue_context.get("reason"),
        question_count=len(question_sequence),
        total_pairs=search_result.get("total_pairs"), candidates=search_result.get("candidate_count", len(dialogue_context.get("candidates") or [])),
        selected_pairs=len(selected_pairs), selected_message_keys=[_apr_diag_ref(x.get("message_id")) for x in selected_pairs if isinstance(x, dict) and x.get("message_id")],
        anchor_message_key=_apr_diag_ref(anchor.get("message_id")), topic_index_count=len(dialogue_context.get("topic_index") or []),
    )

    # Resolve the exact typed output from the selected branch before considering
    # any raster restoration. This prevents a diagram task from borrowing the
    # newest unrelated portrait simply because both live in one chat.
    selected_source_artifact = _selected_branch_artifact_target(dialogue_context, original or current_text)
    if selected_source_artifact:
        dialogue_context["selected_source_artifact"] = selected_source_artifact
        if selected_source_artifact.get("operation") in {"revise", "complete_pending"}:
            dialogue_context["relation"] = "CONTINUE"
            dialogue_context["active_branch_preserved"] = True
            dialogue_context["reason"] = "selected_branch_artifact_action"
            semantic_interpretation["primary_intent"] = "ACTIVE_BRANCH_REPAIR"
            semantic_interpretation["direction"] = "RESOLVE_AGAINST_LATEST_EXCHANGE"
            semantic_interpretation["topic_reference"] = "PREVIOUS_OR_ACTIVE_TOPIC"
            semantic_interpretation["requires_memory"] = True
            semantic_interpretation["active_branch_repair"] = True
            semantic_interpretation["pre_response_route_reason"] = "selected_branch_artifact_action"
            for _step in question_sequence:
                if not isinstance(_step, dict):
                    continue
                _step["relation"] = "CONTINUE"
                _step["semantic_intent"] = "ACTIVE_BRANCH_REPAIR"
                _step["search_direction"] = "RESOLVE_AGAINST_LATEST_EXCHANGE"
                _step["output_types"] = list(dict.fromkeys(["text", selected_source_artifact["family"]]))
                _search = _step.get("dialogue_search") if isinstance(_step.get("dialogue_search"), dict) else {}
                _search.update({"relation": "CONTINUE", "active_branch_repair": True,
                                "selected_source_message_id": selected_source_artifact.get("source_message_id"),
                                "selected_artifact_family": selected_source_artifact.get("family")})
                _step["dialogue_search"] = _search
            _apr_timing_log(
                "selected_branch_artifact_action_linked", None,
                family=selected_source_artifact.get("family"),
                operation=selected_source_artifact.get("operation"),
                source_message_key=_apr_diag_ref(selected_source_artifact.get("source_message_id")),
                pending_previous_output=bool(selected_source_artifact.get("pending_previous_output")),
                affirmative_action_from_latest_answer=bool(selected_source_artifact.get("affirmative_action_from_latest_answer")),
                correction_feedback_linked_to_latest_answer=bool(selected_source_artifact.get("correction_feedback_linked_to_latest_answer")),
                selection_method=selected_source_artifact.get("selection_method"),
            )

    # A follow-up may refer to an image/file from earlier in this conversation.
    # Rehydrate only the assets attached to State Manager's selected anchor/pairs;
    # do not mix older files into NEW requests or when a fresh attachment exists.
    restore_started = time.perf_counter()
    if bool(dialogue_context.get("clarification_needed")):
        # Clarification must be quick and must not restore/load unrelated assets.
        restored_assets = []
    else:
        asset_context = dialogue_context
        _selected_family_for_restore = _artifact_family((selected_source_artifact or {}).get("family"))
        if _selected_family_for_restore and _selected_family_for_restore != "image" and not (visual_context or attachments or file_inputs or file_contents):
            restored_assets = []
        else:
            if len(question_sequence) > 1:
                for question_item, task_context in zip(question_sequence, question_contexts):
                    if (
                        isinstance(task_context, dict)
                        and _text(task_context.get("relation")).upper() == "CONTINUE"
                        and _explicit_prior_asset_reference(question_item.get("request"))
                    ):
                        asset_context = task_context
                        break
            visual_context, attachments, file_inputs, file_contents, restored_assets = _restore_selected_assets(
                uid, identity, asset_context, visual_context, attachments, file_inputs, file_contents,
                current_request=current_text,
            )
    _apr_timing_log(
        "selected_asset_restore", restore_started, user_key=_apr_diag_ref(uid),
        restored_assets=len(restored_assets or []), visual_items=len(visual_context or []),
        file_inputs=len(file_inputs or []), file_contents=len(file_contents or []),
    )

    interpretation_started = time.perf_counter()
    transition_analysis = analyze_dialogue_transition(
        current_request=original or current_text,
        dialogue_context=dialogue_context,
        semantic_interpretation=semantic_interpretation,
    )
    # The request sequence is the authoritative task count after decomposition;
    # enrich the pre-response analysis without changing the existing routing result.
    pre_response_analysis = transition_analysis.setdefault("pre_response_analysis", {})
    if isinstance(pre_response_analysis, dict):
        pre_response_analysis["request_task_count"] = max(1, len(question_sequence))
        pre_response_analysis["analysis_mode"] = "SYNCHRONOUS_LOCAL_NO_EXTRA_MODEL_CALL"
        pre_response_analysis["routing_order"] = [
            "LATEST_APRIL_ANSWER_AND_ACTIVE_BRANCH",
            "AUTHENTICATED_HISTORICAL_BRANCH_SEARCH",
            "NEW_TOPIC",
        ]
        latest_answer_relation = dialogue_context.get("latest_answer_relation") if isinstance(dialogue_context.get("latest_answer_relation"), dict) else {}
        pre_response_analysis["latest_answer_expects_user_input"] = bool(latest_answer_relation.get("expects_user_input"))
        pre_response_analysis["latest_answer_match"] = bool(latest_answer_relation.get("matched"))
        pre_response_analysis["latest_answer_message_id"] = _text(latest_answer_relation.get("message_id"))[:120]
        previous_answer_action = (
            "REPAIR_PREVIOUS_ANSWER" if explicit_previous_answer_action and (
                semantic_interpretation.get("active_branch_repair")
                or semantic_features.get("active_branch_repair")
                or semantic_features.get("explicit_previous_answer_correction")
                or pragmatic_features.get("active_branch_repair")
                or latest_exchange_analysis.get("assistant_output_feedback")
                or latest_exchange_analysis.get("contextual_visual_revision")
                or latest_exchange_analysis.get("contextual_artifact_revision")
                or latest_exchange_analysis.get("unfulfilled_image_contract")
                or latest_exchange_analysis.get("unfulfilled_artifact_contract")
                or latest_exchange_analysis.get("artifact_history_reactivation")
            ) else "DEVELOP_PREVIOUS_ANSWER" if explicit_previous_answer_action
            else "ANSWER_CURRENT_REQUEST"
        )
        pre_response_analysis["self_audit"] = {
            "performed": True,
            "mode": "LOCAL_NO_EXTRA_OPENAI_CALL",
            "latest_answer_checked": bool((transition_analysis.get("previous_exchange") or {}).get("april_answer_excerpt")),
            "user_action": previous_answer_action,
            "branch_route_override": bool(dialogue_context.get("reason") == "pre_response_latest_answer_self_audit"),
            "selected_source_message_id": _text((transition_analysis.get("previous_exchange") or {}).get("message_id"))[:120],
            "task_count": max(1, len(question_sequence)),
            "repair_without_unnecessary_clarification": previous_answer_action == "REPAIR_PREVIOUS_ANSWER",
            "latest_exchange_link": bool(latest_exchange_analysis.get("linked")),
            "latest_exchange_reason": _text(latest_exchange_analysis.get("reason"))[:80],
            "assistant_output_feedback": bool(latest_exchange_analysis.get("assistant_output_feedback")),
            "contextual_visual_revision": bool(latest_exchange_analysis.get("contextual_visual_revision")),
            "contextual_artifact_revision": bool(latest_exchange_analysis.get("contextual_artifact_revision")),
            "unfulfilled_image_contract": bool(latest_exchange_analysis.get("unfulfilled_image_contract")),
            "unfulfilled_artifact_contract": bool(latest_exchange_analysis.get("unfulfilled_artifact_contract")),
            "artifact_history_reactivation": bool(latest_exchange_analysis.get("artifact_history_reactivation")),
            "preferred_history_artifact_family": _text(latest_exchange_analysis.get("preferred_history_artifact_family"))[:32],
            "visual_continuation_link": bool(latest_exchange_analysis.get("visual_continuation_link")),
        }
        pre_response_analysis["request_vector"] = _text(
            semantic_interpretation.get("primary_intent")
            or semantic_interpretation.get("intent")
            or pre_response_analysis.get("request_vector")
            or "UNRESOLVED"
        )[:80]
        pre_response_analysis["request_task_vectors"] = [
            {
                "step_index": item.get("step_index"),
                "intent": _text(item.get("semantic_intent") or item.get("intent"))[:80],
                "relation": _text((item.get("dialogue_search") or {}).get("relation") if isinstance(item.get("dialogue_search"), dict) else item.get("relation"))[:32],
                "output_types": [_text(value)[:32] for value in (item.get("output_types") or [])[:6]],
            }
            for item in question_sequence[:12] if isinstance(item, dict)
        ]
    dialogue_context["dialogue_transition_analysis"] = transition_analysis
    dialogue_thread_context = _build_dialogue_thread_context(
        user_id=uid,
        user_text=original or current_text,
        dialogue_context=dialogue_context,
        question_sequence=question_sequence,
        identity=identity,
        attachments=attachments or [],
    )
    dialogue_thread_context["transition_analysis"] = transition_analysis
    last_turn_link = dialogue_thread_context.get("last_turn_link")
    if isinstance(last_turn_link, dict):
        last_turn_link["interpretive_classification"] = _text(transition_analysis.get("classification"))[:48]
        last_turn_link["response_strategy"] = _text(transition_analysis.get("response_strategy"))[:48]
        last_turn_link["continuation_summary"] = _text(transition_analysis.get("continuation_summary"))[:760]
    interpretation_memory = dict(dialogue_context)
    interpretation_memory["image_delivery_invitation_reply"] = bool(
        _bare_image_object_request(original or current_text)
        and _latest_answer_offers_image(dialogue_context)
    )
    interpretation_memory["dialogue_transition_analysis"] = transition_analysis
    if selected_source_artifact:
        interpretation_memory["selected_source_artifact"] = selected_source_artifact
    interpretation_memory["dialogue_thread_context"] = dialogue_thread_context
    # The inline data URI is private to the renderer/reuse branch and must never
    # enter the model prompt, structured card, or response metadata.
    interpretation_memory["restored_assets"] = [
        {key: value for key, value in item.items() if not str(key).startswith("_")}
        for item in restored_assets if isinstance(item, dict)
    ]
    interpretation = build_interpretation(
        current_request=current_text,
        original_request=original,
        display_language=display_language,
        memory=interpretation_memory,
        attachments=attachments or [],
        visual_context=visual_context or [],
        identity=identity,
        semantic_interpretation=semantic_interpretation,
    )
    # Interpretation may infer an adaptive structured view (for example, a
    # mission diagram for a full spacecraft overview) after the initial task
    # decomposition. Keep that decision synchronized with the sequence that is
    # later sent to Provider, progressive rendering and persistence.
    _interpreted_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    _interpreted_outputs = [
        _text(value).lower() for value in (_interpreted_intent.get("requested_outputs") or [])
        if _text(value)
    ]
    if question_sequence and _interpreted_outputs:
        _sequence_target = question_sequence[-1] if isinstance(question_sequence[-1], dict) else None
        if _sequence_target is not None:
            _sequence_outputs = [
                _text(value).lower() for value in (_sequence_target.get("output_types") or ["text"])
                if _text(value)
            ]
            for _modality in _interpreted_outputs:
                if _modality != "text" and _modality not in _sequence_outputs:
                    _sequence_outputs.append(_modality)
            _sequence_target["output_types"] = list(dict.fromkeys(_sequence_outputs or ["text"]))
            _sequence_contract = _sequence_target.get("action_contract")
            if isinstance(_sequence_contract, dict):
                _sequence_contract["output_types"] = list(_sequence_target["output_types"])
    if selected_source_artifact:
        _selected_family = _artifact_family(selected_source_artifact.get("family"))
        if _selected_family and _selected_family != "image":
            _intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
            _outputs = _intent.get("requested_outputs") if isinstance(_intent.get("requested_outputs"), list) else ["text"]
            _intent["requested_outputs"] = list(dict.fromkeys([*[_text(x).lower() for x in _outputs if _text(x)], _selected_family]))
            _intent.update({
                "task": "answer_request",
                "wants_image": False,
                "wants_diagram": _selected_family == "diagram",
                "wants_graph": _selected_family == "graph",
                "wants_file": _selected_family == "file",
                "artifact_operation": _text(selected_source_artifact.get("operation")) or "revise",
                "artifact_revision_requested": True,
                "selected_source_artifact_family": _selected_family,
            })
            interpretation["intent"] = _intent
            interpretation["selected_source_artifact"] = selected_source_artifact
            _request_structure = interpretation.setdefault("request_structure", {})
            _request_structure["selected_source_artifact"] = selected_source_artifact
            _request_structure["artifact_revision_lineage"] = {
                key: selected_source_artifact.get(key)
                for key in ("family", "source_message_id", "topic_id", "branch_id", "topic_origin_message_id", "revision_chain_id", "operation")
                if selected_source_artifact.get(key) not in (None, "", [], {})
            }
            for _seq_item in question_sequence:
                if isinstance(_seq_item, dict):
                    _seq_item["output_types"] = list(dict.fromkeys(["text", _selected_family]))
                    _seq_item["artifact_operation"] = _intent["artifact_operation"]
            _apr_timing_log(
                "interpretation_bound_to_selected_artifact", None,
                family=_selected_family, operation=_intent["artifact_operation"],
                requested_outputs=_intent["requested_outputs"],
                source_message_key=_apr_diag_ref(selected_source_artifact.get("source_message_id")),
            )
    # Carry the selected active branch's non-text output index into the final
    # interpretation. The thread builder already strips binary payloads and keeps
    # stable IDs/lineage for image, table, graph, code, diagram, file and link
    # artifacts. Do not depend on the latest assistant text to rediscover them.
    active_branch_artifact_index = [
        dict(item) for item in (dialogue_thread_context.get("artifact_index") or [])
        if isinstance(item, dict)
    ][:80]
    interpretation_dialogue = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
    interpretation_dialogue["active_branch_artifact_index"] = active_branch_artifact_index
    interpretation_dialogue["active_branch_artifact_source"] = "authenticated_state_manager_selected_pairs"
    if isinstance(interpretation.get("dialogue"), dict):
        interpretation["dialogue"] = interpretation_dialogue
        continuation_state = interpretation_dialogue.get("continuation_context")
        if isinstance(continuation_state, dict):
            continuation_state["active_branch_artifact_index"] = active_branch_artifact_index
            continuation_state["active_branch_artifact_source"] = "authenticated_state_manager_selected_pairs"
    request_structure = interpretation.setdefault("request_structure", {})
    request_structure["active_branch_artifact_index"] = active_branch_artifact_index
    request_structure["question_sequence"] = question_sequence
    # A local request-quality audit is attached to the same canonical
    # interpretation. It records whether the goal/action/target were resolved,
    # whether clarification is actually needed, and which dialogue source won.
    _question_actions = []
    _question_targets = []
    _question_constraints = []
    _question_success_criteria = []
    _resolved_target_count = 0
    for _question_item in question_sequence[:12]:
        if not isinstance(_question_item, dict):
            continue
        _action_contract = _question_item.get("action_contract") if isinstance(_question_item.get("action_contract"), dict) else {}
        _action_value = _text(_action_contract.get("action") or _question_item.get("semantic_intent"))[:80]
        _resolved_target = _text(_action_contract.get("target") or _question_item.get("topic_reference") or _question_item.get("subject"))[:180]
        _target_value = _resolved_target or _text(_question_item.get("request"))[:180]
        if _action_value:
            _question_actions.append(_action_value)
        if _target_value:
            _question_targets.append(_target_value)
        if _resolved_target:
            _resolved_target_count += 1
        _must_not = _action_contract.get("must_not") if isinstance(_action_contract.get("must_not"), list) else []
        _constraints = _action_contract.get("constraints") if isinstance(_action_contract.get("constraints"), list) else []
        for _constraint in [*_must_not, *_constraints]:
            _constraint_text = _text(_constraint)[:220]
            if _constraint_text and _constraint_text not in _question_constraints:
                _question_constraints.append(_constraint_text)
        _criteria = _action_contract.get("success") if isinstance(_action_contract.get("success"), list) else _action_contract.get("success_criteria")
        if isinstance(_criteria, list):
            for _criterion in _criteria:
                _criterion_text = _text(_criterion)[:220]
                if _criterion_text and _criterion_text not in _question_success_criteria:
                    _question_success_criteria.append(_criterion_text)
    _request_audit_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    _request_audit_dialogue = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
    _clarification_needed = bool(
        _request_audit_intent.get("clarification_needed")
        or any(bool((item.get("action_contract") or {}).get("clarification_needed")) for item in question_sequence if isinstance(item, dict))
    )
    _latest_answer_relation_audit = dialogue_context.get("latest_answer_relation") if isinstance(dialogue_context.get("latest_answer_relation"), dict) else {}
    _selected_pair_count_audit = len(dialogue_context.get("selected_pairs") or []) if isinstance(dialogue_context.get("selected_pairs"), list) else 0
    request_structure["premium_request_audit"] = {
        "schema": "april_premium_request_audit_v1",
        "performed": True,
        "mode": "LOCAL_SEMANTIC_AND_DIALOGUE_AUDIT",
        "current_request_preserved": bool(_text(original or current_text)),
        "task_count": max(1, len(question_sequence)),
        "actions": list(dict.fromkeys(_question_actions))[:12],
        "targets": list(dict.fromkeys(_question_targets))[:12],
        "target_resolved_count": _resolved_target_count,
        "request_quality": "CLARIFICATION_REQUIRED" if _clarification_needed else "ACTIONABLE_WITH_AVAILABLE_CONTEXT",
        "actionable": bool(question_sequence) and not _clarification_needed,
        "well_formed_enough_to_answer": bool(question_sequence) and not _clarification_needed,
        "constraints": _question_constraints[:16],
        "success_criteria": _question_success_criteria[:12],
        "requested_outputs": list(dict.fromkeys(_interpreted_outputs or ["text"])),
        "clarification_needed": _clarification_needed,
        "dialogue_relation": _text(_request_audit_dialogue.get("relation") or dialogue_context.get("relation") or "NEW")[:32],
        "latest_answer_match": bool(_latest_answer_relation_audit.get("matched")),
        "latest_answer_message_id": _text(_latest_answer_relation_audit.get("message_id"))[:120],
        "selected_history_pair_count": _selected_pair_count_audit,
        "history_search_requested": bool(semantic_interpretation.get("history_request") or semantic_interpretation.get("requires_memory")),
        "transition_classification": _text(transition_analysis.get("classification"))[:64],
        "response_strategy": _text(transition_analysis.get("response_strategy"))[:64],
        "ambiguity_policy": "ANSWER_CLEAR_PARTS_AND_ASK_ONE_FOCUSED_QUESTION_ONLY_WHEN_REQUIRED",
    }
    request_structure["answer_sequence_in_order"] = True
    request_structure["question_search_engine"] = "state_manager_per_question_semantic_v5_recent_10_branch_link"
    # Finalize the common request/scene contract only after dialogue arbitration.
    # This keeps Free and Premium aligned when the memory engine reclassifies a
    # clarification as a continuation of the active exchange.
    try:
        # The shared helper is imported with Premium interpretation symbols above.
        _input_modalities = ["text"]
        if has_voice_input:
            _input_modalities.append("voice_transcript")
        if visual_context:
            _input_modalities.append("image")
        if file_inputs or file_contents:
            _input_modalities.append("file")
        _refresh_scene_intent_contract(
            semantic_interpretation, original or current_text,
            dialogue_relation=_text(dialogue_context.get("relation") or semantic_interpretation.get("relation_hint") or "NEW"),
            task_count=len(question_sequence),
            requested_outputs=(
                (interpretation.get("intent") or {}).get("requested_outputs")
                if isinstance(interpretation.get("intent"), dict)
                else ["text"]
            ),
            input_modalities=_input_modalities,
        )
    except Exception as _scene_contract_refresh_error:
        _apr_timing_log(
            "request_scene_contract_refresh_failed", None,
            error=type(_scene_contract_refresh_error).__name__,
        )
    request_structure["semantic_interpretation"] = semantic_interpretation
    request_structure["dialogue_retrieval_plan"] = dict(dialogue_retrieval_plan)
    request_structure["dialogue_transition_analysis"] = transition_analysis
    request_structure["dialogue_transition_analysis_version"] = "april_dialogue_transition_v1"
    request_structure["semantic_interpretation_version"] = "april_request_semantics_v6_transition_analysis"
    request_structure["question_search_count"] = len(question_sequence)

    # A recovered assistant-output image is a valid source for a continuation edit.
    # Only elevate to edit when the user's current wording actually requests a
    # visual modification; a plain reference/status question must not mutate it.
    intent_for_source_audit = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    _selected_artifact_family_for_audit = _artifact_family(
        (selected_source_artifact or {}).get("family")
    )
    # Once State Manager selected a structured source (diagram/table/graph/etc.),
    # a generic edit verb must not reopen the raster editor and replace that
    # source with an unrelated old portrait. Raster editing is allowed only when
    # no typed artifact was selected or the selected family is explicitly image.
    current_visual_edit_requested = bool(
        _selected_artifact_family_for_audit in {"", "image"}
        and (
            _detect_contextual_image_edit(original or current_text)
            or _detect_image_modification(original or current_text)
        )
    )
    selected_edit_source = (
        _select_image_edit_source(visual_context or [], request_text=original or current_text)
        if current_visual_edit_requested else None
    )
    if selected_edit_source and current_visual_edit_requested:
        _source_bytes, _source_mime, _source_item = selected_edit_source
        intent_for_source_audit.update({
            "task": "edit_image",
            "wants_image": True,
            "image_operation": "edit",
            "image_output_permission": True,
            "image_generation_blocked": False,
            "source_image_available": True,
            "source_asset_message_id": _text(_source_item.get("asset_message_id"))[:120],
            "source_asset_role": _text(_source_item.get("asset_role") or "user_input")[:40],
            "source_asset_filename": _text(_source_item.get("filename"))[:200],
            "source_available_from_selected_branch": bool(_source_item.get("recalled_from_memory")),
        })
        requested_outputs = intent_for_source_audit.get("requested_outputs")
        if not isinstance(requested_outputs, list):
            requested_outputs = []
        if "image" not in [str(value).lower() for value in requested_outputs]:
            requested_outputs.append("image")
        intent_for_source_audit["requested_outputs"] = requested_outputs
        request_structure["active_visual_source"] = {
            "available": True,
            "source_message_id": _text(_source_item.get("asset_message_id"))[:120],
            "source_role": _text(_source_item.get("asset_role") or "user_input")[:40],
            "restored_from_selected_branch": bool(_source_item.get("recalled_from_memory")),
            "operation": "edit",
        }
        _apr_timing_log(
            "selected_branch_visual_edit_source_confirmed", None,
            source_message_key=_apr_diag_ref(_source_item.get("asset_message_id")),
            source_role=_text(_source_item.get("asset_role") or "user_input"),
            restored_from_selected_branch=bool(_source_item.get("recalled_from_memory")),
        )
    # Prepare the April Web guide from the current typed Interpretation/action_contract
    # before room selection and renderer planning. This keeps UI navigation semantic,
    # request-scoped, and independent of a second model call.
    try:
        from blocks.C_IT_ROOM import (
            prepare_site_help_interpretation as _prepare_site_help_interpretation,
            _has_site_ui_target as _has_april_site_ui_target,
        )
        _site_screenshot_followup = _premium_is_existing_ui_screenshot_followup(
            original or current_text, dialogue_context
        )
        # C_IT_ROOM has a broad natural-language semantic detector. It must not
        # capture general science/engineering requests merely because they say
        # “show a visual”, “explain”, or “add more”. Premium enters IT Room only
        # when the current turn names a real April/UI target, or when a verified
        # active same-dialogue UI screenshot follow-up supplies that target.
        _site_help_query_for_prepare = original or current_text
        _site_ui_target_confirmed = bool(
            _site_screenshot_followup or _has_april_site_ui_target(_site_help_query_for_prepare)
        )
        _site_help_prepared = False
        if _site_ui_target_confirmed:
            _site_help_prepared = _prepare_site_help_interpretation(
                interpretation,
                _site_help_query_for_prepare,
                question_sequence=question_sequence,
                recent_context=dialogue_context,
            )
        else:
            _apr_timing_log(
                "premium_it_room_skipped_no_ui_target", None,
                request_chars=len(_text(original or current_text)),
                screenshot_followup=bool(_site_screenshot_followup),
            )
        _site_explicit_visual_followup = bool(
            _site_help_prepared and (
                _site_screenshot_followup
                or re.search(
                    r"(?:скриншот\w*|скрин\w*|снимок\s+экрана|screenshot\w*)",
                    _text(original or current_text), re.I,
                ) and re.search(
                    r"(?:покаж\w*|показ\w*|укаж\w*|отмет\w*|обвед\w*|подсвет\w*|show|point\s+out|mark|highlight)",
                    _text(original or current_text), re.I,
                )
            )
        )
        _ui_visual_mode = _premium_interpreted_ui_visual_mode(interpretation, question_sequence)
        if _site_explicit_visual_followup and _ui_visual_mode in {"image", "diagram"}:
            # Synchronize only the renderer already selected by Interpretation.
            # Never choose IMAGE merely because the user said "скриншот".
            _authorize_premium_ui_visualization(
                interpretation, question_sequence, mode=_ui_visual_mode,
                reason=("active_ui_branch_interpreted_visual_followup" if _site_screenshot_followup else "interpreted_ui_visual_request"),
            )
            _apr_timing_log(
                "premium_ui_visualization_authorized", None,
                mode=_ui_visual_mode,
                source="interpretation_action_contract",
                source_screenshot_output=False,
                selected_pair_count=len(dialogue_context.get("selected_pairs") or []) if isinstance(dialogue_context, dict) else 0,
            )
        elif _site_explicit_visual_followup:
            # No renderer was selected by Interpretation: preserve text-only output.
            # The UI subject/context is still resolved for an accurate explanation.
            _apr_timing_log(
                "premium_ui_visualization_not_authorized", None,
                mode="text_only",
                reason="interpretation_did_not_select_image_or_diagram",
                source="interpretation_action_contract",
            )
    except Exception as _site_help_prepare_error:
        _site_help_prepared = False
        _apr_timing_log(
            "site_help_interpretation_prepare_error",
            interpretation_started,
            error=type(_site_help_prepare_error).__name__,
        )
    # Reconcile the final interpreted task with the same C_VIDEO contract used by
    # Free. This is deliberately after artifact-lineage adjustments above so a new
    # video request cannot be overwritten as a generic text revision. Apply it
    # before the final Interpretation log, room selection and request construction.
    question_sequence = _apply_video_intent_contract(
        interpretation, video_plan, question_sequence, original or current_text,
        contract_name="Premium_C_ARTIFACT_CONTRACT",
    )
    request_structure["site_navigation_help"] = bool(_site_help_prepared)
    request_structure["question_relations"] = [
        {
            "step_index": item.get("step_index"),
            "relation": (item.get("dialogue_search") or {}).get("relation", "NEW"),
            "topic": (item.get("dialogue_search") or {}).get("topic", ""),
            "confidence": (item.get("dialogue_search") or {}).get("confidence", 0.0),
        }
        for item in question_sequence
    ]
    _apr_timing_log(
        "interpretation_ready", interpretation_started,
        relation=(interpretation.get("dialogue") or {}).get("relation"),
        task=(interpretation.get("intent") or {}).get("task"),
        requested_outputs=(interpretation.get("intent") or {}).get("requested_outputs"),
        question_sequence_count=len(((interpretation.get("request_structure") or {}).get("question_sequence") or [])),
        semantic_intent=semantic_interpretation.get("primary_intent"),
        search_direction=semantic_interpretation.get("direction"),
        active_branch_repair=bool(semantic_interpretation.get("active_branch_repair")),
        previous_answer_reference=bool(semantic_interpretation.get("previous_answer_reference")),
        factual_verification_request=bool(semantic_interpretation.get("factual_verification_request")),
        history_request=bool(semantic_interpretation.get("history_request")),
        site_navigation_help=bool(_site_help_prepared),
        site_navigation_diagram=bool((interpretation.get("intent") or {}).get("wants_diagram")),
    )

    # C.World is also available to Premium, but the Free-only latency change is
    # isolated in the Free executor. Physical routes bypass image synthesis here
    # too: only a provider-verified map polyline may become a map image.
    world_navigation_plan = None
    try:
        from blocks.C_WORLD_ROOM import resolve_navigation_plan as _resolve_world_navigation_plan
        _selected_user_pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
        _selected_user_pairs = list(_selected_user_pairs) + [
            item for item in (dialogue_context.get("recent_exchange_window") or []) if isinstance(item, dict)
        ]
        world_navigation_plan = _resolve_world_navigation_plan(original or current_text, _selected_user_pairs)
        if isinstance(world_navigation_plan, dict):
            _world_intent = interpretation.setdefault("intent", {})
            if isinstance(_world_intent, dict):
                _world_intent["wants_image"] = False
                _world_intent["wants_diagram"] = False
                _world_intent["explicit_generation_request"] = False
                _world_intent["task"] = "answer_request"
                _world_intent["requested_outputs"] = ["text", "link"]
                _world_intent["image_generation_blocked"] = True
                _world_intent["image_output_permission"] = False
            _world_capabilities = interpretation.get("routing_capabilities")
            if not isinstance(_world_capabilities, list):
                _world_capabilities = []
            for _world_capability in ("maps", "directions", "route_planning", "navigation", "places_search"):
                if _world_capability not in _world_capabilities:
                    _world_capabilities.append(_world_capability)
            interpretation["routing_capabilities"] = _world_capabilities
            interpretation["requested_outputs"] = ["text", "link"]
            interpretation["visual"] = {"generation_required": False, "operation": "none", "source": "C_WORLD_ROOM"}
            _apr_timing_log(
                "world_navigation_intent_resolved", None,
                kind=_text(world_navigation_plan.get("kind")),
                endpoints_present=bool(world_navigation_plan.get("origin") and world_navigation_plan.get("destination")),
                followup=bool(world_navigation_plan.get("followup")),
                image_generation_suppressed=True,
                diagram_repair_suppressed=True,
            )
    except Exception as _world_plan_error:
        _apr_timing_log("world_navigation_intent_unavailable", None, error=type(_world_plan_error).__name__)

    selected_rooms = _select_rooms(interpretation)
    render_plan = _renderer_plan(interpretation, selected_rooms)

    identity["flow_id"] = _text(identity["flow_id"])
    request_build_started = time.perf_counter()
    request = MachineRequest(
        request_id=identity["flow_id"] or str(uuid.uuid4()),
        goal="answer_user_request",
        intent={
            **interpretation,
            "interpretation_id": identity["interpretation_id"],
        },
        conversation={
            "conversation_id": identity["conversation_id"],
            "dialog_id": identity["dialog_id"],
            "message_id": identity["message_id"],
            "current_request": original,
            "resolved_request": current_text,
            "display_language": display_language,
        },
        memory={
            "window_hours": int(dialogue_context.get("window_hours") or 24),
            "relation": dialogue_context["relation"],
            "relation_confidence": dialogue_context["relation_confidence"],
            "dialogue_thread_context": dict(dialogue_thread_context),
            "dialogue_transition_analysis": dict(transition_analysis),
            "latest_assistant_anchor": dict(dialogue_context.get("latest_assistant_anchor") or {}),
            "recent_branch_anchor": dict(dialogue_context.get("recent_branch_anchor") or {}),
            "recent_exchange_window": [dict(item) for item in (dialogue_context.get("recent_exchange_window") or []) if isinstance(item, dict)][:10],
            "latest_answer_relation": dict(dialogue_context.get("latest_answer_relation") or {}),
            "topic_context": dict(dialogue_context.get("topic_context") or {}),
            "topic_context_expansion": dict(dialogue_context.get("topic_context_expansion") or {}),
            "retrieval_profile": dict(dialogue_context.get("retrieval_profile") or {}),
            "dialogue_retrieval_plan": dict(dialogue_retrieval_plan),
            "active_branch": dict(dialogue_context.get("active_branch") or {}),
            "active_work_branch": (
                dict(dialogue_context.get("active_work_branch") or {})
                if dialogue_context.get("hot_work_followup") else {}
            ),
            "hot_work_followup": bool(dialogue_context.get("hot_work_followup")),
            "hot_work_match_reason": _text(dialogue_context.get("hot_work_match_reason"))[:80],
            "user_operation": dict(dialogue_context.get("user_operation") or {}),
            "source_retrieval": dict(dialogue_context.get("source_retrieval") or {}),
            "selected_pairs": (
                dialogue_context.get("selected_pairs") or []
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match"))
                else []
            ),
            # Search candidates/full trace stay internal. Pass only the ranked
            # relevant topic index on a semantic hit, or the broader index for explicit history overview.
            "selected_section": (
                dialogue_context.get("selected_section") or {}
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match"))
                else {}
            ),
            "clarification_needed": bool(dialogue_context.get("clarification_needed")),
            "pending_clarification": dialogue_context.get("pending_clarification") or {},
            "clarification_resolution": dialogue_context.get("clarification_resolution") or {},
            "history_topics": (dialogue_context.get("history_topics") or []) if dialogue_context.get("history_request") else [],
            "topic_index": (dialogue_context.get("topic_index") or []) if (dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match") or dialogue_context.get("relation") == "CONTINUE") else [],
            "known_topic_count": int(dialogue_context.get("known_topic_count") or 0) if (dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match")) else 0,
            "contextual_history_match": bool(dialogue_context.get("contextual_history_match")),
            "history_request": bool(dialogue_context.get("history_request")),
            "requested_topic_count": int(dialogue_context.get("requested_topic_count") or 10) if dialogue_context.get("history_request") else 0,
            "minimum_topic_count": int(dialogue_context.get("minimum_topic_count") or 5) if dialogue_context.get("history_request") else 0,
            "time_window": dict(dialogue_context.get("time_window") or {}),
            "time_filter": dict(dialogue_context.get("time_filter") or {}),
            "topic_table_markdown": (dialogue_context.get("topic_table_markdown") or "") if dialogue_context.get("history_request") else "",
            "anchor": (
                dialogue_context.get("anchor") or {}
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                else {}
            ),
            "restored_assets": restored_assets,
            "selected_source_artifact": selected_source_artifact,
        },
        visual_context={
            "items": visual_context or [],
            "has_input_images": any(
                isinstance(item, dict) and not bool(item.get("internal_reference_only"))
                and _text(item.get("asset_role")).lower() != "internal_reference"
                for item in (visual_context or [])
            ),
            "has_private_ui_reference_images": any(
                isinstance(item, dict) and bool(item.get("internal_reference_only"))
                for item in (visual_context or [])
            ),
            "dialogue_profile_request": bool((interpretation.get("intent") or {}).get("dialogue_profile_request")),
            "dialogue_based_portrait_profile": dict((interpretation.get("visual") or {}).get("dialogue_based_portrait_profile") or {}) if isinstance((interpretation.get("visual") or {}).get("dialogue_based_portrait_profile"), dict) else {},
        },
        available_tools=[r.room_id for r in list_registered_rooms()],
        requested_outputs=list(
            (interpretation.get("intent") or {}).get("requested_outputs") or ["text"]
        ),
        required_competencies=[
            cap
            for room in selected_rooms
            for cap in room.get("capabilities", [])
        ],
        required_artifacts=list(
            (interpretation.get("intent") or {}).get("requested_outputs") or ["text"]
        ),
        routing={
            "single_route": True,
            "canonical_route": CANONICAL_ROUTE,
            "processor_version": PROCESSOR_VERSION,
            "flow_id": identity["flow_id"],
            "dialog_id": identity["dialog_id"],
            "conversation_id": identity["conversation_id"],
            "message_id": identity["message_id"],
            "interpretation_id": identity["interpretation_id"],
            "selected_rooms": selected_rooms,
            "render_plan": render_plan,
            "provider_context_plan": {
                "relation": dialogue_context["relation"],
                "current_request": current_text,
                "active_branch": dict(dialogue_context.get("active_branch") or {}),
                "active_work_branch": (
                    dict(dialogue_context.get("active_work_branch") or {})
                    if dialogue_context.get("hot_work_followup") else {}
                ),
                "hot_work_followup": bool(dialogue_context.get("hot_work_followup")),
                "hot_work_match_reason": _text(dialogue_context.get("hot_work_match_reason"))[:80],
                "user_operation": dict(dialogue_context.get("user_operation") or {}),
                "source_retrieval": dict(dialogue_context.get("source_retrieval") or {}),
                "dialogue_retrieval_plan": dict(dialogue_retrieval_plan),
                "selected_dialogue_chain": (
                    dialogue_context.get("selected_pairs") or []
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else []
                ),
                "selected_section": (
                    dialogue_context.get("selected_section") or {}
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else {}
                ),
                "clarification_needed": bool(dialogue_context.get("clarification_needed")),
                "pending_clarification": dialogue_context.get("pending_clarification") or {},
                "clarification_resolution": dialogue_context.get("clarification_resolution") or {},
                "history_topics": (dialogue_context.get("history_topics") or []) if dialogue_context.get("history_request") else [],
                "topic_index": (dialogue_context.get("topic_index") or []) if dialogue_context.get("history_request") else [],
                "known_topic_count": int(dialogue_context.get("known_topic_count") or 0) if dialogue_context.get("history_request") else 0,
                "history_request": bool(dialogue_context.get("history_request")),
                "requested_topic_count": int(dialogue_context.get("requested_topic_count") or 10) if dialogue_context.get("history_request") else 0,
                "minimum_topic_count": int(dialogue_context.get("minimum_topic_count") or 5) if dialogue_context.get("history_request") else 0,
                "time_window": dict(dialogue_context.get("time_window") or {}),
                "time_filter": dict(dialogue_context.get("time_filter") or {}),
                "topic_table_markdown": (dialogue_context.get("topic_table_markdown") or "") if dialogue_context.get("history_request") else "",
                "anchor": (
                    dialogue_context.get("anchor") or {}
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else {}
                ),
                "restored_assets": restored_assets,
                "selected_source_artifact": selected_source_artifact,
                # Always carry the literal current request in the structured chain.
                # This field is active as a topic switch only for NEW dialogue.
                "new_dialogue_request": original or current_text,
                "new_dialogue_active": (
                    dialogue_context["relation"] == "NEW"
                    and not dialogue_context.get("history_request")
                ),
                "context": {
                    "active_topic": dialogue_context["active_topic"],
                    "reason": dialogue_context["reason"],
                    "confidence": dialogue_context["relation_confidence"],
                    "anchor_topic": (dialogue_context.get("anchor") or {}).get("topic", ""),
                    "active_branch": dict(dialogue_context.get("active_branch") or {}),
                    "active_work_branch": (
                        dict(dialogue_context.get("active_work_branch") or {})
                        if dialogue_context.get("hot_work_followup") else {}
                    ),
                    "hot_work_followup": bool(dialogue_context.get("hot_work_followup")),
                    "user_operation": dict(dialogue_context.get("user_operation") or {}),
                    "source_retrieval": dict(dialogue_context.get("source_retrieval") or {}),
                },
                "mcdowell": {
                    "always": True,
                    "required": True,
                    "role": "presentation_and_render_layout",
                },
                "katex": {
                    "required_for_math": True,
                    "renderer": "FormulaRenderer",
                },
                "provider_policy": {
                    "output_limit": "model_native_no_application_cap",
                    "provider_calls_per_turn": 0 if dialogue_context.get("clarification_needed") else 1,
                    "local_clarification_allowed": True,
                    "retry_count": 0,
                    "question_sequence_required": True,
                },
            },
        },
        constraints={
            "display_language": display_language,
            "provider_output_language": display_language,
            "internal_language": "en",
            "single_route": True,
            "no_legacy_route": True,
            "structured_response": True,
            "context_always_present": True,
            "mcdowell_always_present": True,
            "katex_required_for_math": True,
            "provider_calls_per_turn": 0 if dialogue_context.get("clarification_needed") else 1,
            "provider_retry_count": 0,
            "local_clarification_allowed": True,
            "input_modalities": (interpretation.get("input") or {}).get("modalities", []),
        },
    )
    # Consult C.World beside IT Room; map/place knowledge is additive and does not
    # replace any other renderer selected for the turn.
    if isinstance(world_navigation_plan, dict):
        try:
            from blocks.C_WORLD_ROOM import build_machine_contribution as _build_world_room_contribution
            _world_contribution = _build_world_room_contribution(request, plan=world_navigation_plan)
            _world_context = _world_contribution.get("knowledge_context") if isinstance(_world_contribution, dict) else None
            if isinstance(_world_context, dict):
                _world_context = dict(_world_context)
                _world_context["response_guidance"] = list(_world_contribution.get("prompt_fragments") or [])
                _existing_room_context = request.routing.get("room_knowledge_context")
                _merged_room_context = dict(_existing_room_context) if isinstance(_existing_room_context, dict) else {}
                _merged_room_context["world"] = _world_context
                request.routing["room_knowledge_context"] = _merged_room_context
                request.routing["world_navigation_requested"] = True
                request.routing["world_navigation_plan"] = world_navigation_plan
        except Exception as _world_room_error:
            _apr_timing_log("world_room_context_unavailable", None, error=type(_world_room_error).__name__)

    # Contextual April UI help carries only the exact active screen exchange into
    # provider memory. Durable dialogue/history records remain untouched.
    try:
        from blocks.C_IT_ROOM import apply_active_site_ui_context_to_machine_request as _apply_site_ui_context_anchor
        _apply_site_ui_context_anchor(request)
    except Exception as _site_ui_context_error:
        _apr_timing_log("premium_site_ui_context_anchor_unavailable", None, error=type(_site_ui_context_error).__name__)

    # Always consult C_IT_ROOM for the current user turn, even when another render
    # room was selected. Site help is a knowledge lookup, not a mutually exclusive
    # renderer choice; this fixes missing map context for simple voice questions.
    try:
        from blocks.C_IT_ROOM import (
            build_machine_contribution as _build_it_room_contribution,
            select_april_ui_visual_evidence as _select_it_ui_visual_evidence,
        )
        _it_contribution = _build_it_room_contribution(request)
        _it_context = _it_contribution.get("knowledge_context") if isinstance(_it_contribution, dict) else None
        if isinstance(_it_context, dict) and _it_context.get("site_help_requested"):
            request.routing["site_help_requested"] = True
            # Keep IT Room's verified interface catalogue and its response protocol
            # together in the same canonical request. Merge rather than replace so a
            # second active room (for example C_VIDEO) cannot erase the UI manual.
            _it_context = dict(_it_context)
            _it_context["response_guidance"] = list(_it_contribution.get("prompt_fragments") or [])

            # Premium consumes the IT Room capture registry as an internal UI map.
            # It is used to read the current layout and verified controls; it is never
            # attached as a user-facing image. Build a small source-grounded visual
            # brief so the chosen renderer can reconstruct the interface faithfully.
            _current_ui_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
            _ui_visual_requested = bool(_current_ui_intent.get("ui_visual_reconstruction_request"))
            _ui_visual_mode = _text(
                _current_ui_intent.get("ui_visualization_mode")
                or ((interpretation.get("visual") or {}).get("ui_visualization_mode") if isinstance(interpretation.get("visual"), dict) else "")
            ).lower()
            if _current_ui_intent.get("real_screenshot_unavailable") or _current_ui_intent.get("image_generation_blocked"):
                _ui_visual_requested = False
                _ui_visual_mode = "text_only"
            _guide_for_visual = _it_context.get("web_interface_guide") if isinstance(_it_context.get("web_interface_guide"), dict) else {}
            _guide_screens = _guide_for_visual.get("screens") if isinstance(_guide_for_visual.get("screens"), list) else []
            _guide_screen_ids = [
                _text(item.get("id")).strip() for item in _guide_screens
                if isinstance(item, dict) and _text(item.get("id")).strip()
            ]
            _visual_query_hints = {
                "settings_profile": "профиль личный кабинет premium CURRENT PLAN USER Video Wallet",
                "account_deletion": "профиль личный кабинет premium удаление аккаунта",
                "history_list": "история сохранённые диалоги premium",
                "support_room": "техподдержка обращения premium",
                "community_feed": "сообщество лента публикации",
                "direct_chat": "личный диалог сообщение другу",
                "help_information": "помощь информация справка april",
                "google_auth_modal": "вход google авторизация",
                "chat_home": "главный экран april чат",
            }
            if "account_deletion" in _guide_screen_ids and "settings_profile" not in _guide_screen_ids:
                _guide_screen_ids.insert(0, "settings_profile")
            _visual_rows_by_id: dict[str, dict[str, Any]] = {}
            _visual_source_queries: list[str] = []
            _selection_queries = _guide_screen_ids or ["settings_profile"]
            for _screen_id in _selection_queries[:3]:
                _hint = _visual_query_hints.get(_screen_id, "")
                if not _hint:
                    continue
                _visual_query = f"{current_text} {_hint}".strip()
                _visual_source_queries.append(_visual_query)
                try:
                    _visual_selection = _select_it_ui_visual_evidence(
                        _visual_query, plan="premium", limit=3
                    )
                except Exception:
                    _visual_selection = {}
                for _visual_row in (_visual_selection.get("screens") or []):
                    if isinstance(_visual_row, dict):
                        _visual_id = _text(_visual_row.get("id"))
                        if _visual_id:
                            _visual_rows_by_id.setdefault(_visual_id, _visual_row)
            # Keep only the best matching screen records. If a short follow-up
            # inherits a selected branch, the IT Room query above resolves the
            # actual screen from the guide's screen IDs, not from the word "screen".
            _selected_visual_rows = list(_visual_rows_by_id.values())[:3]
            _base_visual_evidence = _it_context.get("site_ui_visual_evidence") if isinstance(_it_context.get("site_ui_visual_evidence"), dict) else {}
            if not _selected_visual_rows and isinstance(_base_visual_evidence.get("screens"), list):
                _selected_visual_rows = [row for row in _base_visual_evidence.get("screens", []) if isinstance(row, dict)][:2]
            # The sanitized screenshots are visual memory for the model, not deliverables.
            # One reference is enough for text guidance; allow two only when an interpreted
            # image/diagram must reconstruct more than one actual screen.
            _private_ui_reference_count = _attach_premium_private_ui_reference_images(
                _selected_visual_rows,
                visual_context,
                max_images=(2 if _ui_visual_mode == "diagram" else (1 if _ui_visual_requested and _ui_visual_mode == "image" else 0)),
            )
            # C_IT_ROOM attaches the primary saved screenshot to the same Provider
            # visual_context for both plans. Count those existing private references
            # too; the Premium helper must not hide them merely because it skipped a duplicate.
            _private_ui_reference_count = max(
                int(_private_ui_reference_count or 0),
                sum(1 for _item in visual_context if isinstance(_item, dict) and _item.get("internal_reference_only")),
            )
            if isinstance(request.visual_context, dict):
                request.visual_context["has_private_ui_reference_images"] = bool(_private_ui_reference_count)
                request.visual_context["has_input_images"] = any(
                    isinstance(item, dict) and not bool(item.get("internal_reference_only"))
                    and _text(item.get("asset_role")).lower() != "internal_reference"
                    for item in (visual_context or [])
                )
            _it_context["site_ui_visual_evidence"] = {
                **dict(_base_visual_evidence),
                "schema": "april.ui_visual_evidence.selection.v1",
                "query": current_text,
                "plan": "premium",
                "plan_confirmation_required": False,
                "screens": _selected_visual_rows,
                "source_role": "internal_layout_reference_only",
                "selection_queries": _visual_source_queries[:3],
            }

            def _safe_ui_screen(_row: dict[str, Any]) -> dict[str, Any]:
                """Convert a private screen record into user-visible layout facts."""
                _safe: dict[str, Any] = {}
                _title = _text(_row.get("screen_title") or _row.get("title"))
                if _title:
                    _safe["screen_name_as_seen_by_user"] = _title[:180]
                # Page routes remain in the IT Room's private lookup map. Do not
                # copy them into model-facing human guidance or user-facing prose.
                for _key, _public_key, _limit in (
                    ("appearance", "what_the_user_sees", 1800),
                    ("auth_state", "when_this_screen_appears", 180),
                    ("screenshot_use", "visual_reference_quality", 300),
                    ("capture_quality", "reference_quality", 100),
                ):
                    _value = _text(_row.get(_key))
                    if _value:
                        _safe[_public_key] = _value[:_limit]
                _viewport = _row.get("viewport") if isinstance(_row.get("viewport"), dict) else {}
                if _viewport:
                    _safe["reference_orientation"] = _text(_viewport.get("orientation") or "portrait")[:30]
                _landmarks = _row.get("landmarks") if isinstance(_row.get("landmarks"), list) else []
                _safe["visible_parts_in_order"] = [
                    {
                        "location_on_screen": _text(_landmark.get("where") or _landmark.get("position") or _landmark.get("name"))[:180],
                        "visible_label": _text(_landmark.get("label") or _landmark.get("name"))[:160],
                        "what_it_means": _text(_landmark.get("purpose") or _landmark.get("details") or _landmark.get("effect"))[:280],
                    }
                    for _landmark in _landmarks[:16] if isinstance(_landmark, dict)
                ]
                _labels = _row.get("visible_labels") if isinstance(_row.get("visible_labels"), list) else []
                if _labels:
                    _safe["visible_words_and_buttons"] = [_text(value)[:100] for value in _labels[:16] if _text(value)]
                _safe["use_as_private_visual_reference_only"] = True
                return _safe

            _safe_screens = [_safe_ui_screen(row) for row in _selected_visual_rows if isinstance(row, dict)]
            _guide_controls = _guide_for_visual.get("controls") if isinstance(_guide_for_visual.get("controls"), list) else []
            _allowed_screen_ids = {sid.lower() for sid in _guide_screen_ids}
            _verified_controls = []
            for _row in _guide_controls:
                if not isinstance(_row, dict):
                    continue
                _row_screen = _text(_row.get("screen_id")).lower()
                if _allowed_screen_ids and _row_screen and _row_screen not in _allowed_screen_ids and not _row_screen.startswith("render."):
                    continue
                _labels = _row.get("labels") if isinstance(_row.get("labels"), list) else []
                _label = _text(_row.get("label")) or " / ".join(_text(value) for value in _labels[:4] if _text(value))
                _control = {
                    "visible_control_name": _label[:220],
                    "where_the_user_finds_it": _text(_row.get("where") or _row.get("position"))[:220],
                    "appearance": _text(_row.get("control") or _row.get("appearance"))[:240],
                    "what_happens_when_used": _text(_row.get("purpose") or _row.get("effect") or _row.get("does"))[:320],
                    "what_appears_next": _text(_row.get("next") or _row.get("destination"))[:180],
                    "important_condition": _text(_row.get("caution") or _row.get("limits") or _row.get("plan"))[:220],
                }
                _control = {key: value for key, value in _control.items() if value}
                if _control and _control not in _verified_controls:
                    _verified_controls.append(_control)
                if len(_verified_controls) >= 12:
                    break

            _global_visual_language = {}
            try:
                from blocks.C_IT_ROOM import APRIL_UI_VISUAL_EVIDENCE as _APRIL_UI_VISUAL_EVIDENCE
                _raw_visual_language = _APRIL_UI_VISUAL_EVIDENCE.get("global_visual_language")
                if isinstance(_raw_visual_language, dict):
                    _global_visual_language = {
                        _text(key): _text(value)[:260]
                        for key, value in _raw_visual_language.items()
                        if _text(key) and _text(value)
                    }
            except Exception:
                pass
            _ui_reconstruction_map = {
                "reference_kind": "private_map_of_the_actual_April_user_interface",
                "interface_knowledge_source_label": _text(_it_context.get("knowledge_source_label") or "Карта интерфейса April"),
                "interface_knowledge_source_description": _text(_it_context.get("knowledge_source_description"))[:1200],
                "user_facing_vocabulary_rule": "Explain the product function first, then its human-facing section name, where the user finds it, what happens when used and the expected result. Translate English UI labels into the user's language, retaining an original label only when it is visibly printed on the user's current screen and is needed to identify the control. Keep every internal route, query string and API endpoint in the private lookup map only.",
                "visualization_requested_by_interpretation": _ui_visual_requested,
                "visual_format_selected_by_interpretation": _ui_visual_mode or "text_only",
                "screens_as_the_user_sees_them": _safe_screens,
                "visible_controls_and_their_actions": _verified_controls,
                "actual_visual_style": _global_visual_language,
                "dynamic_values_policy": "Never copy personal names, April IDs, Google identities, balances, prices, credit quantities, timestamps or other account-specific values from old captures. Use neutral placeholders unless current authenticated server data supplies the value.",
                "reconstruction_accuracy_policy": "Use internal screenshots only to read verified layout facts. Never reconstruct an unrequested screen or claim a generated image is a screenshot. Do not invent controls, routes or states. Low-resolution references do not provide pixel coordinates.",
                "renderer_policy": "A screenshot means an authentic stored capture, never a generated imitation. For a concrete navigation explanation, the executor may attach a separately vetted, sanitized, readable stored capture as a GalleryBlock example. Label it as a reference, not the user's live screen. This reuse is not image generation. Until GPT Image receives the exact IT Room source PNG through a validated source-conditioned image-edit handoff, block all synthetic April UI screenshots and mockups, even when requested; use the authentic GalleryBlock capture or text. Render a diagram only when Interpretation explicitly selected diagram.",
                "private_visual_reference_images_sent_to_model": int(_private_ui_reference_count),
                "private_visual_reference_policy": "The private model-reference source stays separate and is never attached directly. A separately allow-listed sanitized copy may be included in GalleryBlock for user navigation guidance, provided the capture is readable, plan-compatible, and clearly labelled as an example. It is not an edit source or proof of the viewer's current live state.",
            }
            _it_context["premium_ui_visual_reconstruction"] = _ui_reconstruction_map
            _current_visual = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
            _current_visual["premium_ui_visual_reconstruction"] = _ui_reconstruction_map
            _current_visual["ui_visualization_request"] = _ui_visual_requested
            _current_visual["ui_visualization_mode"] = _ui_visual_mode or _text(_current_visual.get("ui_visualization_mode"))
            _current_visual["ui_visual_never_attach_source_screenshot"] = True
            interpretation["visual"] = _current_visual

            # Remove only outdated screenshot-delivery instructions from this
            # Premium context. Free and the shared IT Room remain untouched.
            _outdated_visual_guidance = (
                "If the user asks for the real/current screenshot of a UI",
                "do not invoke a raster image generator to imitate it",
                "do not draw a fake screenshot or a mock screen panel",
                "use sequential flowchart nodes/edges only",
                "screenshot request alone is never permission to generate",
                "do not create a screen mockup",
            )
            _it_context["response_guidance"] = [
                _fragment for _fragment in (_it_context.get("response_guidance") or [])
                if not any(marker in _text(_fragment).lower() for marker in _outdated_visual_guidance)
            ]
            _it_context["response_guidance"].append(
                "PREMIUM USER-VISIBLE INTERFACE CONTRACT: Explain the actual April function, not the website's internal navigation mechanics. Lead with what the function does; then name the user-facing section in the user's language, show where it is located, give ordered actions and describe the expected result. Use verified labels, screen landmarks, access conditions and current plan data. Translate English card/function labels into the user's language; preserve an English label only when it is visibly present on the user's current screen and is useful as an exact visual match. Never output internal URLs, relative route paths, query strings, API endpoints, module names, room IDs, renderer names, screen IDs or control IDs; examples include /settings, /space, /history, /api/v1/chat, C_IT_ROOM, Premium_executor and settings_profile. Routes remain private lookup data only. A separately vetted sanitized stored capture may be appended by the executor as a GalleryBlock reference example; clearly state that it is not the user's live screen. Reuse of that capture is not image generation. Interpretation alone authorizes new image/diagram generation. Do not invent controls, access states or copy dynamic/private values from old captures."
            )
            request.routing["premium_ui_visual_reconstruction"] = _ui_reconstruction_map
            _apr_timing_log(
                "premium_it_room_internal_visual_map_ready", None,
                screen_count=len(_safe_screens), control_count=len(_verified_controls),
                visualization_requested=_ui_visual_requested,
                visualization_mode=_ui_visual_mode or "text_only",
                private_reference_images=_private_ui_reference_count,
                source_png_delivered=False,
            )

            _existing_room_context = request.routing.get("room_knowledge_context")
            _merged_room_context = dict(_existing_room_context) if isinstance(_existing_room_context, dict) else {}
            _merged_room_context["it"] = _it_context
            request.routing["room_knowledge_context"] = _merged_room_context
            _site_map = _it_context.get("site_navigation_map") if isinstance(_it_context.get("site_navigation_map"), dict) else {}
            _ui_evidence_keys = [
                key for key in (
                    "site_ui_help_playbook", "site_ui_screen_registry",
                    "site_ui_search", "site_ui_screenshot_evidence",
                ) if _it_context.get(key) not in (None, "", [], {})
            ]
            _apr_timing_log(
                "it_room_context_ready", None,
                provider_handoff=True,
                site_navigation_available=bool(_site_map),
                route_count=len(_site_map.get("areas") or []) if isinstance(_site_map.get("areas"), list) else 0,
                guidance_items=len(_it_context["response_guidance"]),
                ui_evidence_keys=_ui_evidence_keys,
                context_keys=len(_it_context),
            )
    except Exception as _room_context_error:
        # Navigation help must never prevent the normal answer path from running.
        _apr_timing_log("room_knowledge_context_unavailable", None, error=type(_room_context_error).__name__)

    if video_plan.get("action") != "none":
        _room_context = request.routing.get("room_knowledge_context") if isinstance(request.routing.get("room_knowledge_context"), dict) else {}
        _room_context["C_VIDEO"] = {
            "action": video_plan.get("action"),
            "required_renderer": "VideoBlock" if video_plan.get("action") in {"generate", "edit"} else "text",
            "analysis_guidance": (
                "Analyze attached video frames in chronological order. Treat frame indices and timestamps as a sampled timeline, "
                "describe only visible evidence, distinguish observed events from inference, identify scene changes and camera movement "
                "only when supported, quote on-screen text only when legible, and explicitly state that audio was not analyzed. "
                "Never infer unseen intervals, dialogue, sounds, identities, or actions. If no frame was extracted, ask for a re-upload "
                "or a supported MP4 conversion instead of guessing."
            ) if video_plan.get("action") == "analyze" else "",
            "edit_guidance": (
                "Perform the requested MP4 operations on the referenced original source. C_VIDEO supports precise trim, centered crop "
                "to 9:16/16:9/1:1, denoise/sharpen/color enhancement, insertion of a second clip into the timeline, or explicit "
                "picture-in-picture overlay. Preserve the main audio track when possible and report any audio limitations accurately. "
                "Never claim an operation was completed unless a valid MP4 was produced and persisted."
            ) if video_plan.get("action") == "edit" else "",
            "generation_guidance": (
                "C_VIDEO is the real execution room for this request. The executor will invoke it and attach the actual MP4. "
                "Do not claim that April cannot create video, do not replace execution with a prompt-only suggestion, "
                "and do not invent a completed result before C_VIDEO returns a valid MP4. Preserve the full scene/action/style/timing direction."
            ) if video_plan.get("action") == "generate" else "",
            "video_frame_count": sum(1 for item in (visual_context or []) if isinstance(item, dict) and _text(item.get("source_type")).lower() in {"video_frame", "recalled_video_frame"}),
        }
        request.routing["room_knowledge_context"] = _room_context

    _apr_timing_log("machine_request_build", request_build_started,
        relation=dialogue_context.get("relation"), selected_pairs=len(dialogue_context.get("selected_pairs") or []),
        candidates=len(dialogue_context.get("candidates") or []), input_chars=len(current_text),
        request_id_key=_apr_diag_ref(getattr(request, "request_id", "")))
    request.fiber.identity.user_id = uid
    # Search index is deliberately separate from binary storage. It contains a
    # bounded source preview, exact filenames/roles and the message ID used to
    # restore original bytes. Historical binary sidecars are no longer persisted.
    request_metadata_started = time.perf_counter()
    attachment_index: list[dict[str, Any]] = []
    for item in (attachments or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename"))[:200],
            "sequence_index": int(item.get("sequence_index", 9999) if item.get("sequence_index") is not None else 9999),
            "kind": _text(item.get("kind") or "file"),
            "mime_type": _text(item.get("mime_type") or item.get("content_type"))[:100],
            "video_frame_count": int(item.get("video_frame_count") or 0),
            "video_analysis_warning": _text(item.get("video_analysis_warning"))[:240],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "source_type": _text(item.get("source_type"))[:100],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis")),
            "source_bytes_attached": (
                bool(item.get("requires_original_analysis"))
                if item.get("recalled_from_memory")
                else (_text(item.get("kind")).lower() in {"image", "text_file"} or bool(item.get("provider_readable", True)) or (_text(item.get("kind")).lower() == "video" and int(item.get("video_frame_count") or 0) > 0))
            ),
        })
    for item in (file_contents or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename") or "file")[:200],
            "sequence_index": int(item.get("sequence_index", 9999) if item.get("sequence_index") is not None else 9999),
            "kind": "text_file",
            "mime_type": _text(item.get("mime_type") or "text/plain")[:100],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "content_preview": _text(item.get("content"))[:4500],
            "reader_truncated": bool(item.get("reader_truncated", False)),
            "source_chars": int(item.get("source_chars") or len(_text(item.get("content")))),
            "summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis", True)),
            "source_bytes_attached": True,
        })
    for item in (visual_context or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename") or "image")[:200],
            "sequence_index": int(item.get("sequence_index", 9999) if item.get("sequence_index") is not None else 9999),
            "kind": "image",
            "mime_type": _text(item.get("mime_type") or "image/*")[:100],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "source_type": _text(item.get("source_type") or "image")[:100],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis")),
            "source_bytes_attached": not bool(item.get("recalled_from_memory")) or bool(item.get("requires_original_analysis")),
        })
    def _attachment_index_order(item: dict[str, Any]) -> int:
        try:
            return int(item.get("sequence_index", 9999))
        except (TypeError, ValueError, OverflowError):
            return 9999

    attachment_index.sort(key=_attachment_index_order)
    unique_index: list[dict[str, Any]] = []
    index_by_asset_key: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for item in attachment_index:
        asset_key = (
            _text(item.get("asset_message_id")),
            _text(item.get("filename")),
            _text(item.get("asset_role")),
            _text(item.get("kind")),
            str(_attachment_index_order(item)),
        )
        existing = index_by_asset_key.get(asset_key)
        if existing is None:
            existing = dict(item)
            index_by_asset_key[asset_key] = existing
            unique_index.append(existing)
        else:
            # Merge rather than discard the richer text-file entry: attachment
            # metadata is appended before the decoded text preview by design.
            for key, value in item.items():
                if value not in (None, "", [], {}):
                    existing[key] = value
    attachment_index = unique_index[:12]
    attachment_refs = [
        {key: item.get(key) for key in ("filename", "kind", "mime_type", "asset_role", "asset_message_id", "source_type", "size_bytes", "sequence_index") if item.get(key) is not None}
        for item in attachment_index
    ]

    request.metadata = {
        "identity": identity,
        "interpretation": interpretation,
        "attachments": attachments or [],
        "attachment_index": attachment_index,
        # Raw file_data is request-scoped only. It is consumed by Provider and
        # is deliberately excluded from structured_request/DB persistence below.
        "file_inputs": [
            {
                "filename": _text(item.get("filename") or "file"),
                "mime_type": _text(item.get("mime_type") or "application/octet-stream"),
                "sequence_index": int(item.get("sequence_index", 9999) if item.get("sequence_index") is not None else 9999),
                "size_bytes": int(item.get("size_bytes") or 0),
                "file_data": _text(item.get("file_data")),
                "asset_role": _text(item.get("asset_role") or "user_input"),
                "asset_message_id": _text(item.get("asset_message_id")),
                "analysis_summary": _text(item.get("analysis_summary"))[:1200],
                "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            }
            for item in file_inputs
        ],
        "file_contents": [
            {
                "filename": _text(item.get("filename") or "file"),
                "mime_type": _text(item.get("mime_type") or "text/plain"),
                "sequence_index": int(item.get("sequence_index", 9999) if item.get("sequence_index") is not None else 9999),
                "size_bytes": int(item.get("size_bytes") or 0),
                "content": _text(item.get("content")),
                "reader_truncated": bool(item.get("reader_truncated", False)),
                "source_chars": int(item.get("source_chars") or len(_text(item.get("content")))),
                "asset_role": _text(item.get("asset_role") or "user_input"),
                "asset_message_id": _text(item.get("asset_message_id")),
                "analysis_summary": _text(item.get("analysis_summary"))[:1200],
                "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            }
            for item in file_contents
        ],
        "translation": translation or {},
    }
    _apr_timing_log("request_metadata_ready", request_metadata_started,
        attachment_index_count=len(attachment_index), visual_items=len(visual_context or []),
        file_inputs_count=len(file_inputs or []), file_contents_count=len(file_contents or []),
        file_content_chars=sum(len(_text(x.get("content"))) for x in (file_contents or []) if isinstance(x, dict)))

    provider_started = time.perf_counter()
    world_navigation_result = None
    time_filter = dialogue_context.get("time_filter") if isinstance(dialogue_context.get("time_filter"), dict) else {}
    time_window = dialogue_context.get("time_window") if isinstance(dialogue_context.get("time_window"), dict) else {}
    temporal_history_lookup = bool(
        dialogue_context.get("history_request")
        or semantic_interpretation.get("history_request")
        or semantic_interpretation.get("history_inventory_request")
    )
    temporal_gap = bool(
        temporal_history_lookup
        and time_filter.get("applied")
        and not time_filter.get("empty")
        and int(time_filter.get("matched_rows") or 0) == 0
    )
    temporal_empty_window = bool(temporal_history_lookup and time_filter.get("applied") and time_filter.get("empty"))
    temporal_outside_retention = bool(temporal_empty_window and time_filter.get("empty_reason") == "outside_retention")
    temporal_future_period = bool(temporal_empty_window and time_filter.get("empty_reason") == "future_period")
    if bool(dialogue_context.get("clarification_needed")):
        # This is a deterministic UI-facing clarification, not a provider fallback.
        # The original request and options are persisted in dialogue_memory_record,
        # so the user's next reply resolves this exact question without losing intent.
        clarification_answer = _text(dialogue_context.get("clarification_prompt"))
        pending = dict(dialogue_context.get("pending_clarification") or {})
        if not clarification_answer:
            clarification_answer = "Уточните, пожалуйста, какой именно раздел продолжить. Исходный запрос сохранён."
        topic_name = _text(pending.get("active_topic") or dialogue_context.get("active_topic")) or "Тема диалога"
        memory_record = {
            "topic": topic_name[:140],
            "summary": "Ожидается уточнение выбранного раздела; исходный запрос сохранён без потери намерения пользователя.",
            "sections": [],
            "entities": [],
            "pending_clarification": pending,
        }
        provider_packet = {"machine_response": {
            "answer": clarification_answer,
            "content": clarification_answer,
            "summary": "Уточнение раздела для продолжения диалога.",
            "render_blocks": [{
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": clarification_answer,
            }],
            "artifacts": [],
            "metadata": {
                "identity": identity,
                "dialogue_memory_record": memory_record,
                "local_clarification": True,
                "provider_calls": 0,
            },
            "internal_answer_en": clarification_answer,
        }}
        provider_ms = 0.0
        _apr_timing_log("local_clarification_ready", provider_started,
            options=len(pending.get("options") or []), active_topic=topic_name,
            original_request_chars=len(_text(pending.get("original_request"))))
    elif temporal_gap or temporal_empty_window:
        # Window labels originate from the parsed Kyiv-local interval. Show the
        # exact empty interval first; adjacent records are explicitly marked as outside.
        raw_label = _text(time_filter.get("label") or time_window.get("label"))
        if " — " in raw_label:
            left, right = raw_label.split(" — ", 1)
            def _pretty_clock(value: str) -> str:
                try:
                    from datetime import datetime
                    return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").strftime("%d.%m.%Y %H:%M")
                except (TypeError, ValueError):
                    return value.strip()
            raw_label = f"{_pretty_clock(left)} — {_pretty_clock(right)}"
        if temporal_outside_retention:
            fallback_answer = (
                f"Указанный период ({raw_label or 'запрошенное время'}) не пересекается с доступным "
                "24-часовым окном Premium. Поэтому я не могу подтвердить, какие диалоги были именно в это время."
            )
            memory_topic = "Поиск истории вне 24-часового окна"
            memory_summary = "Запрошенный период не пересекается с доступным 24-часовым окном Premium."
        elif temporal_future_period:
            fallback_answer = (
                f"Период ({raw_label or 'указанное время'}) ещё не наступил по Киеву. "
                "В сохранённой истории пока нет диалогов за это время."
            )
            memory_topic = "Поиск истории за будущий период"
            memory_summary = "Запрошенный период ещё не наступил; исторических записей за него пока быть не может."
        elif temporal_empty_window:
            fallback_answer = (
                f"Период ({raw_label or 'указанное время'}) не пересекается с прошедшими записями "
                "в доступном 24-часовом окне Premium."
            )
            memory_topic = "Поиск истории по времени"
            memory_summary = fallback_answer
        else:
            fallback_answer = (
                f"Проверила сохранённую историю за {raw_label or 'указанный период'} по Киеву: "
                "внутри этого интервала записей не нашлось."
            )
            neighbors = time_filter.get("neighbors") if isinstance(time_filter.get("neighbors"), dict) else {}
            neighbor_lines = []
            for side, title in (("before", "Ближайшая запись до интервала"), ("after", "Ближайшая запись после интервала")):
                item = neighbors.get(side) if isinstance(neighbors.get(side), dict) else None
                if not item:
                    continue
                topic = _text(item.get("topic")) or "Тема без названия"
                at_label = _text(item.get("time_label")) or "время неизвестно"
                summary = _text(item.get("summary")) or _text(item.get("user"))
                line = f"**{title} — {at_label}:** {topic}."
                if summary and summary.casefold() != topic.casefold():
                    line += f" {summary[:240]}"
                neighbor_lines.append(line)
            if neighbor_lines:
                fallback_answer += "\n\nРядом по времени сохранились такие записи:\n\n" + "\n\n".join(neighbor_lines)
                fallback_answer += "\n\nЭто записи рядом с указанным временем, а не диалоги внутри самого интервала."
            else:
                fallback_answer += " В доступной 24-часовой истории нет и соседних записей до или после него."
            memory_topic = "Поиск истории по времени"
            memory_summary = fallback_answer[:500]

        # Show nearby retained evidence for every empty temporal window, including
        # old/future ranges. These are never presented as matches within the range.
        neighbors = time_filter.get("neighbors") if isinstance(time_filter.get("neighbors"), dict) else {}
        neighbor_lines = []
        if temporal_outside_retention:
            neighbor_titles = {
                "before": "Ближайшая доступная запись до указанного периода (в пределах последних 24 часов)",
                "after": "Ближайшая доступная запись после указанного периода (в пределах последних 24 часов)",
            }
        elif temporal_future_period:
            neighbor_titles = {
                "before": "Последняя доступная запись перед будущим периодом",
                "after": "Ближайшая доступная запись после будущего периода",
            }
        else:
            neighbor_titles = {
                "before": "Ближайшая запись до интервала",
                "after": "Ближайшая запись после интервала",
            }
        for side in ("before", "after"):
            item = neighbors.get(side) if isinstance(neighbors.get(side), dict) else None
            if not item:
                continue
            topic = _text(item.get("topic")) or "Тема без названия"
            at_label = _text(item.get("time_label")) or "время неизвестно"
            summary = _text(item.get("summary")) or _text(item.get("user"))
            line = f"**{neighbor_titles[side]} — {at_label}:** {topic}."
            if summary and summary.casefold() != topic.casefold():
                line += f" {summary[:240]}"
            neighbor_lines.append(line)
        if neighbor_lines:
            if temporal_outside_retention or temporal_future_period:
                fallback_answer += "\n\nБлижайшие записи, которые доступны в сохранённой истории:\n\n" + "\n\n".join(neighbor_lines)
                fallback_answer += "\n\nЭти записи приведены только как ориентир и не подтверждают наличие диалога внутри указанного периода."
            elif temporal_empty_window:
                fallback_answer += "\n\nБлижайшие доступные записи:\n\n" + "\n\n".join(neighbor_lines)
                fallback_answer += "\n\nЭто записи за пределами указанного интервала, а не диалоги внутри него."
        elif temporal_empty_window:
            fallback_answer += "\n\nВ доступной истории Premium за последние 24 часа нет соседних записей, которые можно было бы показать для сравнения."

        provider_packet = {"machine_response": {
            "answer": fallback_answer,
            "content": fallback_answer,
            "summary": fallback_answer[:180],
            "render_blocks": [{
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": fallback_answer,
            }],
            "artifacts": [],
            "metadata": {
                "identity": identity,
                "dialogue_memory_record": {
                    "topic": memory_topic,
                    "summary": memory_summary,
                    "sections": [],
                    "entities": [],
                },
                "local_temporal_history_fallback": True,
                "provider_calls": 0,
            },
            "internal_answer_en": fallback_answer,
        }}
        provider_ms = 0.0
        _apr_timing_log(
            "temporal_gap_response_ready", provider_started,
            matched_rows=int(time_filter.get("matched_rows") or 0),
            neighbor_sides=sum(1 for side in (time_filter.get("neighbors") or {}).values() if isinstance(side, dict)),
            outside_retention=temporal_outside_retention,
            answer_chars=len(fallback_answer), provider_calls=0,
        )
    else:
        if isinstance(world_navigation_plan, dict):
            try:
                from blocks.C_WORLD_ROOM import build_navigation_response as _build_world_navigation_response
                world_navigation_result = await asyncio.to_thread(
                    _build_world_navigation_response,
                    request,
                    plan=world_navigation_plan,
                    language=display_language,
                )
                if isinstance(world_navigation_result, dict) and world_navigation_result.get("handled"):
                    _world_machine = world_navigation_result.get("machine_response")
                    if isinstance(_world_machine, dict):
                        _world_metadata = _world_machine.setdefault("metadata", {})
                        if isinstance(_world_metadata, dict):
                            _world_metadata["identity"] = identity
                    provider_packet = {"machine_response": _world_machine if isinstance(_world_machine, dict) else {}}
                    provider_ms = round((time.perf_counter() - provider_started) * 1000, 1)
                    _apr_timing_log(
                        "world_navigation_fast_path", provider_started,
                        provider_calls=0,
                        kind=_text(world_navigation_plan.get("kind")),
                        route_verified=bool(world_navigation_result.get("route_data")),
                        map_image=bool(world_navigation_result.get("map_image_url")),
                    )
                else:
                    world_navigation_result = None
            except Exception as _world_fast_path_error:
                world_navigation_result = None
                _apr_timing_log("world_navigation_fast_path_unavailable", None, error=type(_world_fast_path_error).__name__)
        if not isinstance(world_navigation_result, dict):
            try:
                provider_packet = await generate_text(request)
            except Exception as exc:
                # A history search already has authenticated, database-backed evidence.
                # If only the Provider/compaction layer fails, show that evidence locally
                # rather than returning HTTP 500 and an empty chat bubble. Ordinary NEW
                # questions still raise normally; this is not a generic model fallback.
                selected_history_pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
                selected_branch_is_authenticated = bool(
                    selected_history_pairs
                    and (
                        _text(dialogue_context.get("relation")).upper() == "CONTINUE"
                        or dialogue_context.get("hot_work_followup")
                        or dialogue_context.get("contextual_history_match")
                    )
                )
                history_fallback_allowed = bool(
                    dialogue_context.get("history_request")
                    or dialogue_context.get("contextual_history_match")
                    or selected_branch_is_authenticated
                )
                if not history_fallback_allowed:
                    raise

                found_topics = [dict(item) for item in (
                    dialogue_context.get("history_topics") or dialogue_context.get("topic_index") or []
                ) if isinstance(item, dict)]
                found_pairs = [dict(item) for item in (dialogue_context.get("selected_pairs") or []) if isinstance(item, dict)]
                topic_count = int(dialogue_context.get("known_topic_count") or len(found_topics) or 0)
                explicit_window = dialogue_context.get("time_window") or {}
                time_filter = dialogue_context.get("time_filter") or {}
                overview_request = str(semantic_interpretation.get("primary_intent") or "").upper() == "HISTORY_SUMMARY"
                overview_request = overview_request or bool(semantic_interpretation.get("history_inventory_request"))

                if not found_topics and not found_pairs:
                    if topic_count > 0:
                        fallback_answer = (
                            f"В сохранённой истории не нашёл однозначного совпадения по запросу «{current_text[:160]}». "
                            "Не буду подменять тему случайными записями. Уточни, пожалуйста, одну-две детали темы."
                        )
                        memory_topic = "Поиск темы в истории"
                        memory_summary = "В сохранённой истории есть записи, но поиск не подтвердил тематическое совпадение."
                    elif bool(time_filter.get("applied")) or bool(explicit_window.get("has_constraint")):
                        fallback_answer = "В сохранённой истории за указанный период записей не найдено."
                        memory_topic = "Проверка истории по времени"
                        memory_summary = "Поиск по сохранённой истории за указанный период выполнен; записей не найдено."
                    else:
                        fallback_answer = "В сохранённой истории за доступный период записей нет."
                        memory_topic = "Проверка истории диалога"
                        memory_summary = "Поиск по сохранённой истории выполнен; записей не найдено."
                elif overview_request:
                    visible_topics = found_topics[:max(1, min(10, int(dialogue_context.get("requested_topic_count") or 10)))]
                    lines = [f"В доступной истории найдено тем: {len(visible_topics)}."]
                    for index, item in enumerate(visible_topics, 1):
                        name = str(item.get("topic") or item.get("last_question") or "Тема без названия").strip()
                        summary = str(item.get("summary") or "").strip()
                        lines.append(f"{index}. **{name}**" + (f" — {summary}" if summary else ""))
                    if topic_count > len(visible_topics):
                        lines.append(f"Показано {len(visible_topics)} наиболее релевантных/свежих тем из {topic_count} найденных.")
                    fallback_answer = "\n\n".join(lines)
                    memory_topic = "Обзор сохранённой истории"
                    memory_summary = f"Локально сформирован обзор {len(visible_topics)} тем из сохранённой истории."
                else:
                    anchor_topic = ""
                    anchor_summary = ""
                    if found_topics:
                        anchor_topic = str(found_topics[0].get("topic") or found_topics[0].get("last_question") or "").strip()
                        anchor_summary = str(found_topics[0].get("summary") or "").strip()
                    if found_pairs:
                        pair = found_pairs[0]
                        anchor_topic = str(pair.get("topic") or anchor_topic or "Найденная тема").strip()
                        pair_summary = str(pair.get("memory_summary") or pair.get("summary") or "").strip()
                        anchor_summary = anchor_summary or pair_summary
                        user_line = str(pair.get("user") or pair.get("user_text") or "").strip()
                        # Prefer April's exact saved answer over the compact 440-char
                        # memory outline. The outline remains a fallback only.
                        april_line = str(
                            pair.get("assistant_last_message") or pair.get("april_text")
                            or pair.get("april") or pair.get("assistant_message") or ""
                        ).strip()
                        restored_blocks, restore_stats = _restore_saved_renderer_blocks(
                            pair,
                            (interpretation.get("intent") or {}).get("requested_outputs") or request.requested_outputs,
                            original or current_text,
                        )
                        if restored_blocks:
                            restored_types = restore_stats.get("restored_types") or []
                            if restore_stats.get("periodic_table_status") == "normalized_118_elements":
                                fallback_answer = (
                                    "Нашла исходную периодическую таблицу в сохранённой ветке. Проверила, что в ней есть все "
                                    "118 атомных номеров, и разложила элементы по отдельным ячейкам стандартной сетки из "
                                    "18 групп и 7 периодов. В Excel также добавлены листы «Все элементы», «Лантаноиды» и "
                                    "«Актиноиды». Данные взяты из сохранённой таблицы; новые химические сведения не подставляла."
                                )
                            else:
                                body_parts = [f"Нашла исходный артефакт из сохранённой ветки **{anchor_topic}**."]
                                if user_line:
                                    body_parts.append(f"**Исходный запрос:** {user_line}")
                                body_parts.append(
                                    "Модель не смогла завершить перестройку в этом запросе. Ниже восстановлена исходная "
                                    "структура артефакта без изменений; это не новая исправленная версия."
                                )
                                fallback_answer = "\n\n".join(body_parts)
                        else:
                            body_parts = [f"Нашёл запись в истории по теме **{anchor_topic}**."]
                            if user_line:
                                body_parts.append(f"**Твой запрос:** {user_line}")
                            if april_line:
                                body_parts.append(f"**Ответ April:** {april_line}")
                            elif anchor_summary:
                                body_parts.append(anchor_summary)
                            fallback_answer = "\n\n".join(body_parts)
                    else:
                        fallback_answer = f"Нашёл связанную тему в истории: **{anchor_topic or 'тема без названия'}**."
                        if anchor_summary:
                            fallback_answer += f"\n\n{anchor_summary}"
                    memory_topic = (anchor_topic or "Найденная запись истории")[:180]
                    memory_summary = (anchor_summary or fallback_answer)[:500]

                provider_packet = {"machine_response": {
                    "answer": fallback_answer,
                    "content": fallback_answer,
                    "summary": fallback_answer[:180],
                    "render_blocks": ([{
                        "type": "text",
                        "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                        "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                        "content": fallback_answer,
                    }] + (restored_blocks if found_pairs and "restored_blocks" in locals() else [])),
                    "artifacts": [],
                    "metadata": {
                        "identity": identity,
                        "dialogue_memory_record": {
                            "topic": memory_topic,
                            "summary": memory_summary,
                            "sections": [],
                            "entities": [],
                        },
                        "local_history_fallback": True,
                        "provider_calls": 0,
                        "fallback_reason": type(exc).__name__,
                        "restored_source_message_id": str((found_pairs[0].get("message_id") or found_pairs[0].get("source_message_id") or "") if found_pairs else "")[:120],
                        "restored_renderer_stats": restore_stats if found_pairs and "restore_stats" in locals() else {},
                        "local_history_fallback_notice": (
                            "Сохранённая таблица восстановлена и подготовлена для Excel; исходные 118 элементов разложены по ячейкам."
                            if found_pairs and "restore_stats" in locals() and restore_stats.get("periodic_table_status") == "normalized_118_elements"
                            else "Восстановлен исходный артефакт из истории; его содержимое не было изменено, поскольку модель не завершила перестройку."
                            if found_pairs and "restored_blocks" in locals() and restored_blocks else ""
                        ),
                    },
                    "internal_answer_en": fallback_answer,
                }}
                _apr_timing_log(
                    "history_fallback_ready", provider_started,
                    fallback_reason=type(exc).__name__, history_topics=len(found_topics),
                    selected_pairs=len(found_pairs), answer_chars=len(fallback_answer),
                    authenticated_branch_fallback=bool(selected_branch_is_authenticated),
                    restored_render_blocks=len(restored_blocks) if found_pairs and "restored_blocks" in locals() else 0,
                    restored_render_types=restore_stats.get("restored_types", []) if found_pairs and "restore_stats" in locals() else [],
                    periodic_table_status=restore_stats.get("periodic_table_status", "not_applicable") if found_pairs and "restore_stats" in locals() else "not_applicable",
                )
            provider_ms = round((time.perf_counter() - provider_started) * 1000, 1)
    provider_machine = provider_packet.get("machine_response") if isinstance(provider_packet, dict) else {}
    provider_machine = provider_machine if isinstance(provider_machine, dict) else {}
    provider_meta_for_log = provider_machine.get("metadata") if isinstance(provider_machine.get("metadata"), dict) else {}
    _apr_timing_log("provider_wait_complete", provider_started,
        request_id_key=_apr_diag_ref(getattr(request, "request_id", "")), provider_ms=provider_ms,
        answer_chars=len(_text(provider_machine.get("answer") or provider_machine.get("content"))),
        render_blocks=len(provider_machine.get("render_blocks") or []), artifacts=len(provider_machine.get("artifacts") or []),
        input_tokens=(provider_meta_for_log.get("usage") or {}).get("input_tokens"),
        output_tokens=(provider_meta_for_log.get("usage") or {}).get("output_tokens"),
        provider_fallback=bool(provider_meta_for_log.get("provider_fallback")),
        provider_retries=provider_meta_for_log.get("provider_retries", 0),
        provider_output_limit=provider_meta_for_log.get("provider_output_limit", 12000),
        local_clarification=bool(provider_meta_for_log.get("local_clarification")))

    raw = provider_packet.get("machine_response") if isinstance(provider_packet, dict) else None
    if not isinstance(raw, dict):
        raise RuntimeError("PROVIDER_CONTRACT_MISSING")

    # A provider-activated C_WEB_ROOM route must survive the Executor's second
    # interpretation/output gate. The Provider mutates a shallow request copy;
    # synchronize the authoritative output allow-list explicitly before packaging.
    provider_metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    web_delivery = provider_metadata.get("web_search_delivery") if isinstance(provider_metadata.get("web_search_delivery"), dict) else {}
    if web_delivery.get("required"):
        _web_allowed_outputs = web_delivery.get("renderer_outputs") if isinstance(web_delivery.get("renderer_outputs"), list) else ["text", "link"]
        _web_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
        _web_outputs = _web_intent.get("requested_outputs") if isinstance(_web_intent.get("requested_outputs"), list) else []
        _web_outputs = list(_web_outputs)
        for _web_output in ["text", "link", *[v for v in _web_allowed_outputs if v in {"diagram", "table", "graph"}]]:
            if _web_output not in _web_outputs:
                _web_outputs.append(_web_output)
        _web_intent["requested_outputs"] = _web_outputs
        _web_intent["wants_links"] = True
        _web_intent["external_web_search_required"] = True
        _web_intent["web_search_delivery"] = dict(web_delivery)
        interpretation["intent"] = _web_intent
        interpretation["requested_outputs"] = list(dict.fromkeys([
            *(interpretation.get("requested_outputs") or []), *_web_outputs
        ]))
        request.requested_outputs = list(dict.fromkeys([
            *(request.requested_outputs or []), *_web_outputs
        ]))
        _apr_timing_log(
            "web_research_delivery_contract_propagated", None,
            performed=bool(web_delivery.get("performed")),
            verified_source_count=int(web_delivery.get("verified_source_count") or 0),
            renderer_outputs=_web_outputs,
            image_generation_allowed=False,
            scene_contract_required=True,
        )

    # IT Room enrichment is performed once by the provider parser before response normalization.

    # A selected artifact revision is complete only if the response contains a
    # value-bearing block of the same family. Text saying "done" is not a renderer.
    if selected_source_artifact and _text(selected_source_artifact.get("operation")) in {"revise", "complete_pending"}:
        _expected_family = _artifact_family(selected_source_artifact.get("family"))
        _response_blocks = raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []
        _has_concrete_revision = any(
            isinstance(_block, dict)
            and _artifact_family(_block.get("type") or _block.get("artifact_type") or _block.get("kind") or _block.get("renderer")) == _expected_family
            and _artifact_block_is_concrete(_block, _expected_family)
            for _block in _response_blocks
        )
        if not _has_concrete_revision:
            _source_pair = next((item for item in (dialogue_context.get("selected_pairs") or [])
                                 if isinstance(item, dict) and _text(item.get("message_id")) == _text(selected_source_artifact.get("source_message_id"))), None)
            if _source_pair is None and isinstance(dialogue_context.get("anchor"), dict):
                _candidate_anchor = dialogue_context.get("anchor")
                if _text(_candidate_anchor.get("message_id")) == _text(selected_source_artifact.get("source_message_id")):
                    _source_pair = _candidate_anchor
            _restored_source_blocks = []
            if _source_pair:
                _restored_source_blocks, _ = _restore_saved_renderer_blocks(
                    _source_pair, [_expected_family], original or current_text
                )
            _notice = (
                "Не удалось подтвердить новую версию артефакта: в ответе не сформирован корректный блок результата. "
                "Ниже оставляю исходный сохранённый материал, не выдавая его за изменённый."
            )
            raw["answer"] = (_text(raw.get("answer") or raw.get("content")) + "\n\n" + _notice).strip()
            raw["content"] = raw["answer"]
            if _restored_source_blocks:
                raw["render_blocks"] = [*_response_blocks, *_restored_source_blocks]
                raw.setdefault("artifacts", []).extend(deepcopy(_restored_source_blocks))
            raw.setdefault("metadata", {})["artifact_revision"] = {
                "status": "not_completed",
                "family": _expected_family,
                "source_message_id": selected_source_artifact.get("source_message_id"),
                "topic_id": selected_source_artifact.get("topic_id"),
                "branch_id": selected_source_artifact.get("branch_id"),
                "revision_chain_id": selected_source_artifact.get("revision_chain_id"),
                "source_restored_unchanged": bool(_restored_source_blocks),
            }
            _apr_timing_log(
                "artifact_revision_output_missing", None,
                family=_expected_family,
                source_message_key=_apr_diag_ref(selected_source_artifact.get("source_message_id")),
                source_restored_unchanged=bool(_restored_source_blocks),
            )
        else:
            raw.setdefault("metadata", {})["artifact_revision"] = {
                "status": "revised",
                "family": _expected_family,
                "source_message_id": selected_source_artifact.get("source_message_id"),
                "topic_id": selected_source_artifact.get("topic_id"),
                "branch_id": selected_source_artifact.get("branch_id"),
                "revision_chain_id": selected_source_artifact.get("revision_chain_id"),
            }
            for _block in _response_blocks:
                if not isinstance(_block, dict) or _artifact_family(_block.get("type") or _block.get("artifact_type") or _block.get("kind")) != _expected_family:
                    continue
                _block.setdefault("source_message_id", selected_source_artifact.get("source_message_id"))
                _block.setdefault("topic_id", selected_source_artifact.get("topic_id"))
                _block.setdefault("branch_id", selected_source_artifact.get("branch_id"))
                _block.setdefault("topic_origin_message_id", selected_source_artifact.get("topic_origin_message_id"))
                _block.setdefault("revision_of", selected_source_artifact.get("source_message_id"))
                _block.setdefault("revision_chain_id", selected_source_artifact.get("revision_chain_id"))
                _block.setdefault("revision_status", "revised")
                break

    provider_metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    asset_summary_started = time.perf_counter()
    _persist_asset_analysis_summaries(
        uid,
        identity,
        attachment_index,
        provider_metadata.get("dialogue_memory_record"),
    )
    _apr_timing_log("asset_summary_persist", asset_summary_started, attachment_index_count=len(attachment_index))

    response_package_started = time.perf_counter()
    answer = _text(raw.get("answer") or raw.get("content"))
    if not answer:
        # The provider can validly return a text render block while omitting the
        # duplicate top-level `answer` field. Recover it before packaging; otherwise
        # the executor can emit a blank bubble or fail despite having visible text.
        for _block in (raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []):
            if not isinstance(_block, dict):
                continue
            _kind = _text(_block.get("type") or _block.get("artifact_type") or "text").lower()
            if _kind not in {"text", "markdown", "message", "message_text"}:
                continue
            _candidate = _text(_block.get("content") or _block.get("text") or _block.get("markdown"))
            if _candidate:
                answer = _candidate
                break
    if not answer:
        # Keep a truthful, non-empty textual explanation when only a concrete
        # artifact survived normalization. Never replace the artifact with prose.
        for _block in (raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []):
            if not isinstance(_block, dict):
                continue
            _explanation = _text(_block.get("explanation") or _block.get("caption") or _block.get("title"))
            if _explanation:
                answer = _explanation
                break
    if not answer:
        raise RuntimeError("CANONICAL_ANSWER_MISSING")
    raw["answer"] = answer
    if not _text(raw.get("content")):
        raw["content"] = answer

    # Artifact retrieval is distinct from artifact revision. When the user asks
    # to show a saved structured result, use the value-bearing payload in the
    # selected authenticated branch as the canonical renderer source if the
    # Provider returned prose or an empty renderer shell only.
    _artifact_request_text = original or current_text
    _artifact_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    _artifact_kind = _resolve_artifact_delivery_kind(
        _artifact_request_text, _artifact_intent.get("requested_outputs") or []
    )
    _artifact_is_revision = bool(
        _text(_artifact_intent.get("task")).lower() in {"edit_image", "edit_artifact", "revise_artifact"}
        or re.search(
            r"(?:добав\w*|исправ\w*|измен\w*|обнов\w*|передел\w*|редакт\w*|дорис\w*|убер\w*|замен\w*|"
            r"add|edit|change|update|revise|modify|remove|replace)",
            _artifact_request_text, re.IGNORECASE,
        )
    )
    _artifact_is_retrieval = bool(
        _artifact_kind in {"table", "graph", "diagram", "formula", "code", "file", "link", "copy", "gallery", "audio", "video"}
        and not _artifact_is_revision
        and re.search(
            r"(?:покаж\w*|подним\w*|подым\w*|верни\w*|восстанов\w*|достань\w*|найди\w*|"
            r"открой\w*|вывед\w*|отобраз\w*|пришл\w*|выдай\w*|скачай\w*|где|"
            r"show|restore|recover|retrieve|bring\s+back|display|find|open|where|download|give)",
            _artifact_request_text, re.IGNORECASE,
        )
    )
    if _artifact_is_retrieval:
        _artifact_pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
        def _has_recoverable_artifact_source(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            renderer_rows = item.get("assistant_structured_output")
            protected = item.get("protected_structured_data")
            protected_rows = protected.get("items") if isinstance(protected, dict) else None
            return bool(
                (isinstance(renderer_rows, list) and renderer_rows)
                or (isinstance(protected_rows, list) and protected_rows)
            )

        _artifact_pair = next((item for item in _artifact_pairs if _has_recoverable_artifact_source(item)), None)
        if _artifact_pair is None:
            _artifact_anchor = dialogue_context.get("anchor") if isinstance(dialogue_context.get("anchor"), dict) else {}
            _artifact_pair = _artifact_anchor if _has_recoverable_artifact_source(_artifact_anchor) else None
        if _artifact_pair is not None:
            _restored_structured, _restored_structured_stats = _restore_saved_renderer_blocks(
                _artifact_pair, [_artifact_kind, "file"], _artifact_request_text
            )
            if _restored_structured:
                _existing_kinds = {
                    _text(block.get("type") or block.get("artifact_type") or block.get("renderer")).lower()
                    for block in (raw.get("render_blocks") or []) if isinstance(block, dict)
                }
                _family_aliases = {"graph": {"graph", "chart", "plot", "graphblock"}, "diagram": {"diagram", "svg", "flowchart", "mermaid"}, "table": {"table", "tableblock"}, "formula": {"formula", "math"}, "code": {"code", "codeblock"}, "link": {"link", "hyperlink"}, "copy": {"copy", "copyblock"}}
                _wanted_aliases = _family_aliases.get(_artifact_kind, {_artifact_kind})
                _has_existing_value = any(
                    kind in _wanted_aliases and isinstance(block, dict)
                    and any(value not in (None, "", [], {}) for value in (block.get("payload"), block.get("data"), block.get("content"), block.get("code")))
                    for kind, block in [
                        (_text(item.get("type") or item.get("artifact_type") or item.get("renderer")).lower(), item)
                        for item in (raw.get("render_blocks") or []) if isinstance(item, dict)
                    ]
                )
                if not _has_existing_value:
                    raw.setdefault("render_blocks", []).extend(_restored_structured)
                    raw.setdefault("artifacts", []).extend(deepcopy(_restored_structured))
                    _apr_timing_log(
                        "selected_saved_artifact_rehydrated", None,
                        artifact_kind=_artifact_kind,
                        restored_blocks=len(_restored_structured),
                        restored_types=_restored_structured_stats.get("restored_types", []),
                        source_message_key=_apr_diag_ref(_artifact_pair.get("message_id")),
                    )
                    answer = f"Нашёл сохранённый артефакт из выбранной ветки. Ниже восстановлен исходный результат без изменений."
                    raw["answer"] = answer
                    raw["content"] = answer
                    raw["summary"] = answer[:180]
                    for _text_block in raw.get("render_blocks") or []:
                        if isinstance(_text_block, dict) and _text(_text_block.get("type") or _text_block.get("artifact_type")).lower() in {"text", "message", "answer", "markdown", "message_text"}:
                            _text_block["content"] = answer
                            _text_block["text"] = answer
                            break

    image_intent_for_answer = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    image_task = _text(image_intent_for_answer.get("task"))
    if image_task == "request_source_image":
        answer = _image_edit_message(interpretation, "missing_source")
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = "Редактирование ожидает исходное изображение."
        raw["render_blocks"] = [{
            "type": "text",
            "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
            "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
            "content": answer,
        }]
        raw["artifacts"] = []
    elif image_task == "edit_image":
        # The model can incorrectly claim editing is unavailable. The executor owns
        # the actual edit operation, so show truthful processing text until it returns.
        answer = _image_edit_message(interpretation, "processing")
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = "Редактирование исходного изображения."
        raw["render_blocks"] = [{
            "type": "text",
            "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
            "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
            "content": answer,
        }]
        raw["artifacts"] = []
    else:
        answer, _image_text_reconciled = _reconcile_new_image_source_text(answer, raw, interpretation)
        if _image_text_reconciled:
            _apr_timing_log("image_text_contract_reconciled", None, mode="new_image_intent_corrected_before_progressive_text")

    # Premium graph responses can accidentally expose the provider's internal
    # Python-dict envelope as prose while also returning a valid GraphBlock.
    # Normalize the raw provider result BEFORE package_provider_response() runs.
    # Do not reference `packaged` here: it is created below, after table recovery.
    _render_input = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
    _render_request_text = _text(
        _render_input.get("original_request") or _render_input.get("normalized_request") or original or current_text
    )
    _answer_before_graph_cleanup = answer
    _raw_blocks_for_graph_cleanup = raw.get("render_blocks")
    answer, _graph_dump_cleaned = _sanitize_graph_dump_in_answer(
        answer, _raw_blocks_for_graph_cleanup
    )
    _answer_before_graph_repair = answer
    answer, _graph_interpolation_text_repaired = _repair_graph_text_answer(
        answer, _render_request_text, _raw_blocks_for_graph_cleanup
    )

    if answer != _answer_before_graph_cleanup:
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = answer[:180]
        # Keep raw text aliases aligned before the canonical packaging pass.
        # This prevents a serialized dictionary from reappearing in a stale block.
        _block_list = raw.get("render_blocks")
        if isinstance(_block_list, list):
            _known_prior_texts = {
                str(value).strip()
                for value in (_answer_before_graph_cleanup, _answer_before_graph_repair)
                if isinstance(value, str) and value.strip()
            }
            for _block in _block_list:
                if not isinstance(_block, dict):
                    continue
                _kind = str(
                    _block.get("type") or _block.get("artifact_type") or _block.get("renderer") or "text"
                ).lower()
                if _kind not in {
                    "text", "markdown", "message", "message_text", "message_text_block",
                    "message_textblock", "messagetextblock", "answer",
                }:
                    continue
                _candidate = next((
                    _block.get(_key) for _key in ("content", "text", "markdown", "display_text")
                    if isinstance(_block.get(_key), str) and _block.get(_key).strip()
                ), "")
                if _candidate.strip() in _known_prior_texts or _parse_serialized_graph_answer(_candidate):
                    for _key in ("content", "text", "markdown", "display_text"):
                        if _key in _block:
                            _block[_key] = answer
                    if isinstance(_block.get("payload"), dict):
                        for _key in ("content", "text", "markdown", "display_text", "answer", "summary"):
                            if _key in _block["payload"]:
                                _block["payload"][_key] = answer
        _apr_timing_log(
            "graph_user_text_repaired", None,
            serialized_payload_removed=_graph_dump_cleaned,
            interpolation_narrative_repaired=_graph_interpolation_text_repaired,
            before_chars=len(_answer_before_graph_cleanup),
            after_chars=len(answer),
        )

    # Recover HTML tables emitted into prose or text render blocks. This is a
    # post-provider compatibility repair: an actual table must never reach React
    # as literal <table>/<td> tags. Existing text/table blocks are kept distinct.
    _original_answer = answer
    _recovered_prose, _recovered_tables = _extract_html_table_blocks(answer)
    _recovery_source_kind = "answer" if _recovered_tables else ""
    _recovery_source_index: int | None = None
    _recovery_source_key = "content"
    if not _recovered_tables:
        _candidate_blocks = raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []
        for _block_index, _candidate in enumerate(_candidate_blocks):
            if not isinstance(_candidate, dict):
                continue
            _kind = _text(_candidate.get("type") or _candidate.get("artifact_type") or _candidate.get("renderer")).lower()
            if _kind not in {"text", "markdown", "message", "message_text", "message_text_block", "answer"}:
                continue
            _key = next((key for key in ("content", "text", "markdown") if isinstance(_candidate.get(key), str) and _candidate.get(key)), "content")
            _candidate_text = _text(_candidate.get(_key))
            _clean_candidate, _candidate_tables = _extract_html_table_blocks(_candidate_text)
            if _candidate_tables:
                _recovered_prose = _clean_candidate
                _recovered_tables = _candidate_tables
                _recovery_source_kind = "render_block"
                _recovery_source_index = _block_index
                _recovery_source_key = _key
                break

    if _recovered_tables:
        _existing_blocks = raw.get("render_blocks") if isinstance(raw.get("render_blocks"), list) else []
        _table_blocks_exist = any(
            isinstance(_block, dict)
            and _text(_block.get("type") or _block.get("artifact_type") or _block.get("renderer")).lower()
                in {"table", "tableblock", "table_block"}
            for _block in _existing_blocks
        )
        if _recovery_source_kind == "answer":
            answer = _recovered_prose
            raw["answer"] = answer
            raw["content"] = answer
            raw["summary"] = _text(raw.get("summary") or answer[:180])[:180]
        _synced_blocks = []
        for _block_index, _block in enumerate(_existing_blocks):
            if not isinstance(_block, dict):
                continue
            _copy = dict(_block)
            _kind = _text(_copy.get("type") or _copy.get("artifact_type") or _copy.get("renderer") or "text").lower()
            _is_text = _kind in {"text", "markdown", "message", "message_text", "message_text_block", "answer"}
            if _is_text and _recovery_source_kind == "answer":
                _key = next((key for key in ("content", "text", "markdown") if key in _copy), "content")
                _copy[_key] = answer
                _copy["content"] = answer
                _copy["text"] = answer
                _synced_blocks.append(_copy)
                _recovery_source_kind = "answer_synced"
                continue
            if _is_text and _recovery_source_index == _block_index:
                _copy[_recovery_source_key] = _recovered_prose
                _copy["content"] = _recovered_prose
                _copy["text"] = _recovered_prose
            _synced_blocks.append(_copy)
        if not any(isinstance(_block, dict) and _text(_block.get("type") or _block.get("artifact_type")).lower() in {"text", "markdown", "message", "message_text", "message_text_block", "answer"} for _block in _synced_blocks):
            _synced_blocks.insert(0, {
                "type": "text", "artifact_type": "text", "renderer": "MessageTextBlock",
                "viewer": "MessageTextBlock", "content": answer if _recovery_source_index is None else _original_answer,
                "text": answer if _recovery_source_index is None else _original_answer,
                "source_room": "C_TABLE_ROOM", "integrity_repaired": True,
            })
        # If a structured TableBlock already exists, keep it and only remove raw HTML
        # from prose. Otherwise inject the reconstructed table payload exactly once.
        if not _table_blocks_exist:
            _synced_blocks.extend(_recovered_tables)
        raw["render_blocks"] = _synced_blocks
        _apr_timing_log(
            "html_table_recovered_to_tableblock",
            None,
            count=(0 if _table_blocks_exist else len(_recovered_tables)),
            existing_table_block=_table_blocks_exist,
            source=_recovery_source_kind,
            row_counts=[len(block.get("payload", {}).get("rows", [])) for block in _recovered_tables],
            header_counts=[len(block.get("payload", {}).get("headers", [])) for block in _recovered_tables],
        )

    # The existing TextModule participates only as the canonical response
    # packaging/sanitization layer; it never creates a second Provider call.
    raw_blocks = [dict(x) for x in (raw.get("render_blocks") or []) if isinstance(x, dict)]
    raw_artifacts = [dict(x) for x in (raw.get("artifacts") or []) if isinstance(x, dict)]
    wants_image = bool((interpretation.get("intent") or {}).get("wants_image"))
    video_generation_requested = _text(video_plan.get("action") or "none").lower() in {"generate", "edit"}
    if video_generation_requested:
        # Provider prose can describe a planned video, but it cannot attest that
        # a file exists. Discard empty/provider-authored video shells. C_VIDEO will
        # insert the canonical VideoBlock only after receiving an actual MP4.
        raw_blocks = [
            block for block in raw_blocks
            if _text(block.get("type") or block.get("artifact_type") or "").lower() != "video"
        ]
        raw_artifacts = [
            artifact for artifact in raw_artifacts
            if _text(artifact.get("type") or artifact.get("artifact_type") or "").lower() != "video"
        ]
    if not wants_image:
        _unrequested_image_types = {
            "image", "images", "gallery", "generated_image", "generated_image_gallery",
            "image_artifact", "image_data", "image_gallery", "image_collection",
            "image_spec", "image_generation", "image_generated", "generate_image",
            "preview_image", "photo", "picture",
        }
        raw_blocks = [
            block for block in raw_blocks
            if (
                str(block.get("type") or block.get("artifact_type") or "").lower() not in _unrequested_image_types
                or _is_verified_web_image_gallery_block(block)
            )
        ]
        raw_artifacts = [
            artifact for artifact in raw_artifacts
            if str(artifact.get("type") or artifact.get("artifact_type") or "").lower() not in _unrequested_image_types
        ]
    else:
        # Image specs remain available in raw provider data for the generator,
        # but a prompt-only block is not a Web image and must not become one.
        raw_blocks = [
            block for block in raw_blocks
            if str(block.get("type") or block.get("artifact_type") or "").lower() not in {"image", "gallery"}
            or _has_concrete_image_source(block)
        ]
        raw_artifacts = [
            artifact for artifact in raw_artifacts
            if str(artifact.get("type") or artifact.get("artifact_type") or "").lower()
                not in {"image", "generated_image", "image_artifact", "image_data", "gallery"}
            or _has_concrete_image_source(artifact)
        ]

    _april_ui_reference_gallery = None
    _april_ui_help_active = bool(
        (interpretation.get("request_structure") or {}).get("site_navigation_help")
        or request.routing.get("site_help_requested")
        or (interpretation.get("intent") or {}).get("site_navigation_help")
    )
    if _april_ui_help_active:
        try:
            from blocks.C_IT_ROOM import (
                build_april_ui_reference_gallery as _build_april_ui_reference_gallery,
                sanitize_april_ui_user_payload as _sanitize_april_ui_user_payload,
                sanitize_april_ui_user_text as _sanitize_april_ui_user_text,
                _site_full_interface_overview_requested as _site_full_interface_overview_requested,
            )
            _ui_language = str(display_language or "ru")
            # Translate visible feature labels and strip technical page paths from
            # the answer and every user-facing block. The private route atlas stays intact.
            answer = _sanitize_april_ui_user_text(answer, _ui_language)
            raw["answer"] = answer
            raw["content"] = _sanitize_april_ui_user_text(raw.get("content") or answer, _ui_language)
            raw["summary"] = _sanitize_april_ui_user_text(raw.get("summary") or answer[:180], _ui_language)
            raw_blocks = _sanitize_april_ui_user_payload(raw_blocks, _ui_language)
            raw_artifacts = _sanitize_april_ui_user_payload(raw_artifacts, _ui_language)
            _gallery_query = str(request.conversation.get("current_request") or current_text or "")
            _gallery_request = {
                "query": _gallery_query,
                "authenticated_plan": "premium",  # This executor is entered only after Premium entitlement is resolved.
                "constraints": {"display_language": _ui_language},
                "intent": request.intent,
                "routing": request.routing,
            }
            _gallery_limit = 4 if _site_full_interface_overview_requested(_gallery_query) else 2
            _april_ui_reference_gallery = _build_april_ui_reference_gallery(
                _gallery_request, max_images=_gallery_limit
            )
        except Exception as _april_ui_delivery_error:
            _apr_timing_log(
                "premium_it_room_reference_gallery_unavailable", None,
                error=type(_april_ui_delivery_error).__name__,
            )

    packaged = package_provider_response(
        answer=answer,
        content=_text(raw.get("content") or answer),
        summary=_text(raw.get("summary") or answer[:180]),
        render_blocks=raw_blocks,
        artifacts=raw_artifacts,
    )

    # The stored sanitized reference gallery is appended after the strict visual
    # renderer filter. It is an approved product-help reference, not model-generated
    # output, so a text-only navigation interpretation can still display it.
    _apr_timing_log("response_package_ready", response_package_started, answer_chars=len(answer),
        raw_render_blocks=len(raw_blocks), raw_artifacts=len(raw_artifacts),
        packaged_blocks=len(packaged.get("render_blocks") or []), packaged_artifacts=len(packaged.get("artifacts") or []))

    request_structure = interpretation.get("request_structure") if isinstance(interpretation.get("request_structure"), dict) else {}
    presentation_sequence = request_structure.get("presentation_sequence") if isinstance(request_structure.get("presentation_sequence"), list) else []
    graph_policy = (interpretation.get("intent") or {}).get("graph_policy") if isinstance((interpretation.get("intent") or {}).get("graph_policy"), dict) else {}
    _early_image_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    _early_image_task = _text(_early_image_intent.get("task")).lower()
    _early_image_operation = _text(_early_image_intent.get("image_operation")).lower()
    _source_missing_only = _early_image_task == "request_source_image" or _early_image_operation == "request_source"
    _visual_declined_without_plan = _provider_declined_visual_output(raw) and not _has_safe_alternative_visual_plan(raw)
    image_pending = bool(
        _early_image_intent.get("wants_image")
        and bool(_early_image_intent.get("image_output_permission", True))
        and not bool(_early_image_intent.get("image_generation_blocked"))
        and not _source_missing_only
        and not _visual_declined_without_plan
        and not bool(_early_image_intent.get("image_status_request"))
        and not bool(_early_image_intent.get("reuse_saved_image"))
        and (not bool(provider_metadata.get("provider_fallback")) or _early_image_operation == "edit")
    )
    # The same C_VIDEO interpretation plan controls generation and editing.
    # Video analysis alone uses sampled frames in the normal Premium model call.
    video_action = _text(video_plan.get("action") or "none").lower()
    _video_intent = interpretation.get("intent") if isinstance(interpretation, dict) and isinstance(interpretation.get("intent"), dict) else {}
    _video_outputs = _video_intent.get("requested_outputs") if isinstance(_video_intent.get("requested_outputs"), list) else []
    _video_generation_authorized = bool(
        video_action in {"generate", "edit"}
        and _video_intent.get("wants_video") is True
        and "video" in {_text(value).lower() for value in _video_outputs if _text(value)}
        and _video_intent.get("video_generation_authorized") is True
        and _video_intent.get("video_execution_owner") == "C_VIDEO"
    )
    if video_action in {"generate", "edit"} and not _video_generation_authorized:
        video_plan.update({"action": "none", "requires_video_provider": False, "requires_ffmpeg": False, "artifact_type": "text"})
        video_action = "none"
        _apr_timing_log("c_video_operation_blocked", None, plan="premium", reason="interpretation_did_not_authorize_video")
    video_generation_requested = video_action in {"generate", "edit"}
    # Test accounts may use the provider's trial credits only when the
    # server-side test flag and the per-account allow-list both match.
    # Commercial users still require the explicit rights flag and verified cost.
    _magic_hour_ready = _magic_hour_video_ready(uid)
    # An edit may run locally through FFmpeg; generation always needs Magic Hour.
    video_provider_configured = _magic_hour_ready if (video_action == "generate" or bool(video_plan.get("requires_video_provider"))) else True
    video_pending = bool(video_generation_requested and video_provider_configured)

    # Do not stream model-authored capability refusals while C_VIDEO is actively
    # rendering. The final response is written only after the provider result is
    # known (success or a specific failure), but the early scene must be truthful.
    if video_pending:
        _video_language = str(display_language or "en").lower().split("-")[0]
        _video_pending_copy = {
            "ru": "Генерирую видео. Подготавливаю MP4 — это может занять несколько минут.",
            "uk": "Генерую відео. Готую MP4 — це може тривати кілька хвилин.",
            "en": "Generating your video. Preparing the MP4; this may take a few minutes.",
        }
        answer = _localized_video_status(_video_language, "pending") or _video_pending_copy.get(_video_language, _video_pending_copy["en"])
        _sync_packaged_answer(packaged, answer)
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = answer[:180]

    # First publish all text and non-image typed renderers. The Web replaces this
    # provisional SceneContract with the final one, while the image generator keeps
    # running and the existing visual typing indicator remains active.
    if progress_sink:
        try:
            progressive_blocks = prepare_render_blocks_for_room_dispatch(
                packaged.get("render_blocks") or [],
                answer=answer,
                requested_outputs=(interpretation.get("intent") or {}).get("requested_outputs") or [],
                graph_policy=graph_policy,
                current_request=_render_request_text,
            )
            progressive_blocks = [block for block in progressive_blocks if str(block.get("type") or "").lower() not in {"image", "gallery"}]
            progressive_blocks = _apply_presentation_sequence(progressive_blocks, answer, presentation_sequence)
            stable_scene_id = _stable_scene_id(identity)
            partial_scene = {
                "scene_id": stable_scene_id,
                "turn_id": identity["message_id"],
                "flow_id": identity["flow_id"],
                "answer": answer,
                "content": answer,
                "render_blocks": progressive_blocks,
                "partial": True,
                "status": "rendering" if (image_pending or video_pending) else "text_ready",
            }
            progress_sink({
                "type": "partial_answer",
                "stage": "text_ready",
                "data": {
                    "success": True,
                    "answer": answer,
                    "content": answer,
                    "summary": packaged.get("summary") or answer[:180],
                    "render_blocks": progressive_blocks,
                    "scene_contract": partial_scene,
                    "message_id": identity["message_id"],
                    "flow_id": identity["flow_id"],
                    "scene_id": stable_scene_id,
                    "partial": True,
                },
            })
            _apr_timing_log(
                "progressive_text_ready",
                None,
                message_key=_apr_diag_ref(identity.get("message_id")),
                scene_id=stable_scene_id,
                render_blocks=len(progressive_blocks),
                text_blocks=sum(1 for block in progressive_blocks if str(block.get("type") or "").lower() in {"text", "message", "answer", "markdown", "message_text"}),
                image_pending=image_pending, video_pending=video_pending,
            )
            if image_pending or video_pending:
                pending_kind = "video" if video_pending else "image"
                pending_step = next((item for item in presentation_sequence if item.get("final_output") and pending_kind in (item.get("output_types") or [])), None)
                if pending_step is None:
                    pending_steps = [item for item in presentation_sequence if pending_kind in (item.get("output_types") or [])]
                    pending_step = pending_steps[-1] if pending_steps else None
                progress_sink({
                    "type": "render_pending",
                    "stage": "rendering",
                    "render_type": pending_kind,
                    "step_index": int((pending_step or {}).get("step_index") or 1),
                    "title": _text((pending_step or {}).get("title") or ("Video generation" if video_pending else "Image generation")),
                    "message_id": identity["message_id"],
                    "flow_id": identity["flow_id"],
                    "scene_id": stable_scene_id,
                    "partial": True,
                })
        except Exception as progress_error:
            _apr_timing_log("progressive_handoff_skipped", None, error=type(progress_error).__name__)

    # C.World already places its provider-backed GalleryBlock in the machine
    # response. Google serves the image directly to the client; this server does
    # not download, duplicate, or persist a copy of the map.
    world_map_image_result = None
    image_result = None
    image_results: list[dict[str, Any]] = []
    image_generation_failed = False
    image_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    is_image_edit_operation = bool(
        image_intent.get("image_operation") == "edit"
        or _text(image_intent.get("task")) == "edit_image"
    )
    image_task_is_missing_source = (
        _text(image_intent.get("task")).lower() == "request_source_image"
        or _text(image_intent.get("image_operation")).lower() == "request_source"
    )
    visual_declined_without_plan = _provider_declined_visual_output(raw) and not _has_safe_alternative_visual_plan(raw)
    image_generation_allowed = bool(
        world_map_image_result
        or image_intent.get("wants_image")
        and bool(image_intent.get("image_output_permission", True))
        and not bool(image_intent.get("image_generation_blocked"))
        and not image_task_is_missing_source
        and not bool(image_intent.get("image_status_request"))
        and not visual_declined_without_plan
        and (not bool(provider_metadata.get("provider_fallback")) or is_image_edit_operation)
    )
    _apr_timing_log(
        "image_generation_gate", None,
        wants_image=bool(image_intent.get("wants_image")),
        image_generation_blocked=bool(image_intent.get("image_generation_blocked")),
        task=_text(image_intent.get("task")),
        image_operation=_text(image_intent.get("image_operation")),
        source_missing_only=bool(image_task_is_missing_source),
        provider_visual_refusal=bool(visual_declined_without_plan),
        allowed=bool(image_generation_allowed),
    )
    if image_generation_allowed:
        image_started = time.perf_counter()
        if world_map_image_result:
            # The route raster already came from the verified static-map provider.
            # Pass it through GalleryBlock; do not call GPT Image for a navigation map.
            image_result = world_map_image_result
            _apr_timing_log("world_verified_map_passthrough", None, image_bytes=len(image_result.get("image_bytes") or b""))
        elif is_image_edit_operation:
            _emit_image_workflow_stage("generating")
            try:
                image_result = await _edit_image_artifact(interpretation, visual_context or [])
            except Exception as image_edit_error:
                _apr_timing_log(
                    "image_edit_failed", None,
                    error=type(image_edit_error).__name__,
                    source_available=bool((interpretation.get("intent") or {}).get("source_image_available")),
                )
                image_result = None
            if image_result is None:
                # An edit is a constrained operation on the selected source. Never
                # call the generator as a fallback: that creates a new, unrelated
                # image and detaches the active branch from the user's photograph.
                _apr_timing_log(
                    "image_edit_no_generation_fallback", None,
                    message_key=_apr_diag_ref(identity.get("message_id")),
                    source_message_key=_apr_diag_ref(image_intent.get("source_asset_message_id")),
                )
        elif image_intent.get("reuse_saved_image"):
            saved_output = _select_restored_output_image(
                restored_assets, original or current_text, dialogue_context
            )
            _apr_timing_log(
                "saved_image_candidate_selected", None,
                restored_image_candidates=sum(
                    1 for item in (restored_assets or [])
                    if isinstance(item, dict)
                    and _text(item.get("kind")).lower() == "image"
                    and _text(item.get("asset_role")).lower() in {"april_output", "assistant_output", "generated"}
                    and _text(item.get("_content_data_uri")).startswith("data:image/")
                ),
                selected_source_message_key=_apr_diag_ref((saved_output or {}).get("asset_message_id")),
                current_subject_match=bool(saved_output),
            )
            decoded_saved = _decode_asset_data_uri(saved_output.get("_content_data_uri")) if saved_output else None
            if decoded_saved:
                saved_bytes, saved_mime = decoded_saved
                saved_width = int((saved_output or {}).get("width") or 0)
                saved_height = int((saved_output or {}).get("height") or 0)
                if len(saved_bytes) >= 24 and saved_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    import struct as _struct
                    saved_width = saved_width or int(_struct.unpack(">I", saved_bytes[16:20])[0])
                    saved_height = saved_height or int(_struct.unpack(">I", saved_bytes[20:24])[0])
                saved_image_item = {
                    "src": _mime_data_uri(saved_bytes, saved_mime or "image/png"),
                    "mime_type": saved_mime or "image/png",
                    "width": saved_width,
                    "height": saved_height,
                    "alt": _text((saved_output or {}).get("prompt") or "Сохранённое изображение предыдущей сцены")[:180],
                    "caption": "Изображение восстановлено из сохранённой сцены",
                }
                reused_artifact = {
                    "artifact_type": "image",
                    "type": "image",
                    "mime_type": saved_mime or "image/png",
                    "width": saved_width,
                    "height": saved_height,
                    "payload": {
                        "kind": "generated_image",
                        "artifact_type": "image",
                        "mime_type": saved_mime or "image/png",
                        "width": saved_width,
                        "height": saved_height,
                        "images": [saved_image_item],
                    },
                }
                image_result = {
                    "success": True,
                    "image_bytes": saved_bytes,
                    "mime_type": saved_mime or "image/png",
                    "width": saved_width,
                    "height": saved_height,
                    "prompt": _text((saved_output or {}).get("prompt"))[:1200],
                    "artifact": reused_artifact,
                    "reused": True,
                }
                _apr_timing_log("saved_image_reuse", None, reused=True, image_bytes=len(saved_bytes), message_key=_apr_diag_ref((saved_output or {}).get("asset_message_id")))
        if image_result is None and not is_image_edit_operation and not image_intent.get("image_status_request") and not image_intent.get("reuse_saved_image") and not image_task_is_missing_source and not visual_declined_without_plan:
            try:
                image_result = await _generate_image_artifact(
                    interpretation,
                    raw,
                    identity,
                )
            except Exception as image_generation_error:
                image_generation_failed = True
                image_result = None
                _apr_timing_log(
                    "image_generation_failed", None,
                    error=type(image_generation_error).__name__,
                    message_key=_apr_diag_ref(identity.get("message_id")),
                )
            if isinstance(image_result, dict) and not image_result.get("success", True):
                image_generation_failed = True
                _apr_timing_log(
                    "image_generation_failed", None,
                    error=_text(image_result.get("error_code") or image_result.get("error") or "IMAGE_GENERATION_FAILED")[:120],
                    message_key=_apr_diag_ref(identity.get("message_id")),
                )
                image_result = None
        if isinstance(image_result, dict) and image_result.get("success", True) and image_result.get("image_bytes"):
            image_results = [image_result]

        # A single user turn may explicitly request several pictures or split into
        # multiple image-bearing subtasks. Generate a bounded number of distinct
        # variants and put all of them into the same GalleryBlock/SceneContract;
        # never repeat the first raster merely to satisfy a requested count.
        request_structure = interpretation.get("request_structure") if isinstance(interpretation.get("request_structure"), dict) else {}
        raw_question_sequence = request_structure.get("question_sequence") if isinstance(request_structure.get("question_sequence"), list) else []
        image_subrequests: list[str] = []
        raw_image_specs = raw.get("image_specs") if isinstance(raw.get("image_specs"), list) else []
        normalized_image_specs: list[dict[str, Any]] = [
            item for item in raw_image_specs if isinstance(item, dict)
        ][:4]
        for image_spec_item in normalized_image_specs:
            spec_prompt = _text(
                image_spec_item.get("openai_structured_visual_plan_semantic")
                or image_spec_item.get("visual_generation_prompt")
                or image_spec_item.get("image_prompt")
                or image_spec_item.get("prompt")
                or image_spec_item.get("description")
            )
            if spec_prompt and spec_prompt not in image_subrequests:
                image_subrequests.append(spec_prompt)
        for question in ([] if normalized_image_specs else raw_question_sequence):
            if not isinstance(question, dict):
                continue
            outputs = question.get("output_types") or question.get("outputs") or []
            if isinstance(outputs, str):
                outputs = [outputs]
            request_part = _text(question.get("request") or question.get("text"))
            if request_part and any(_text(kind).lower() == "image" for kind in outputs):
                if request_part not in image_subrequests:
                    image_subrequests.append(request_part)
        original_user_request = _text((interpretation.get("input") or {}).get("original_request"))
        explicit_count_match = re.search(
            r"(?:\b([2-4])\s*(?:разн\w*\s+)?(?:картинк\w*|изображени\w*|иллюстраци\w*|фото\w*|images?|pictures?|illustrations?|photos?)\b|"
            r"\b(?:images?|pictures?|illustrations?|photos?)\s*(?:x|×)?\s*([2-4])\b)",
            original_user_request.lower().replace("ё", "е"), re.IGNORECASE,
        )
        requested_count = int(next((part for part in explicit_count_match.groups() if part), "1")) if explicit_count_match else 1
        asks_for_several = bool(re.search(
            r"(?:нескольк\w*\s+(?:разн\w*\s+)?(?:картинк\w*|изображени\w*|иллюстраци\w*|фото\w*)|"
            r"разн\w*\s+(?:картинк\w*|изображени\w*|иллюстраци\w*|фото\w*)|"
            r"several\s+(?:different\s+)?(?:images?|pictures?|illustrations?|photos?)|multiple\s+(?:different\s+)?(?:images?|pictures?|illustrations?|photos?))",
            original_user_request.lower().replace("ё", "е"), re.IGNORECASE,
        ))
        if asks_for_several:
            requested_count = max(requested_count, 2)
        requested_count = max(1, min(4, max(requested_count, len(image_subrequests))))
        is_generation = bool(
            image_result
            and not image_intent.get("reuse_saved_image")
            and not image_result.get("reused")
            and image_intent.get("image_operation") != "edit"
            and _text(image_intent.get("task")) != "edit_image"
        )
        if is_generation and requested_count > 1 and not world_map_image_result:
            base_spec = _build_image_spec(raw, interpretation, identity)
            extra_jobs = []
            for variant_index in range(1, requested_count):
                variant_spec = dict(base_spec or {})
                if not variant_spec:
                    continue
                if variant_index < len(image_subrequests):
                    variant_brief = image_subrequests[variant_index]
                    # Separate semantic readings receive distinct image plans and
                    # rasters; never blend two identities into one ambiguous image.
                    variant_prompt = variant_brief
                    if variant_index < len(normalized_image_specs):
                        variant_spec_source = normalized_image_specs[variant_index]
                        for safe_key in ("image_caption", "caption", "title", "alt", "step_index", "step_title"):
                            if variant_spec_source.get(safe_key) not in (None, "", [], {}):
                                variant_spec[safe_key] = variant_spec_source[safe_key]
                else:
                    variant_prompt = (
                        _text(variant_spec.get("prompt"))
                        + f"\n\nCreate complementary image variant {variant_index + 1} of {requested_count}. "
                        + "It must not duplicate another image from this answer: use a distinctly different composition, camera/viewpoint, layout, and focal emphasis while keeping the same requested subject and facts. "
                        + "Return one standalone image, not a collage or contact sheet."
                    )
                variant_spec["prompt"] = variant_prompt[:12000]
                variant_spec["openai_structured_visual_plan_semantic"] = variant_prompt[:12000]
                base_caption = _text(variant_spec.get("image_caption") or variant_spec.get("request_anchor") or original_user_request)
                variant_spec["image_caption"] = (f"{base_caption} — вариант {variant_index + 1}")[:300]
                extra_jobs.append(_generate_image_artifact(
                    interpretation, raw, identity, spec_override=variant_spec
                ))
            if extra_jobs:
                extra_results = await asyncio.gather(*extra_jobs, return_exceptions=True)
                for result_index, result_item in enumerate(extra_results, start=2):
                    if isinstance(result_item, dict) and result_item.get("success", True):
                        # Keep generated raster identities/prompt variants separate.
                        result_item.setdefault("variant_index", result_index)
                        image_results.append(result_item)
                    else:
                        _apr_timing_log(
                            "complementary_image_failed", None,
                            variant_index=result_index,
                            error=(type(result_item).__name__ if isinstance(result_item, BaseException) else _text((result_item or {}).get("error"))[:100]),
                        )
        if is_image_edit_operation and isinstance(image_result, dict) and image_result.get("image_bytes"):
            _emit_image_workflow_stage("saving")
        _apr_timing_log(
            "image_edit" if image_intent.get("image_operation") == "edit" else "image_generation",
            image_started,
            succeeded=bool(image_result),
            reused=bool((image_result or {}).get("reused")),
            image_count=len(image_results),
            requested_image_count=requested_count,
            source_message_key=_apr_diag_ref((image_result or {}).get("source_asset_message_id")),
        )
        if image_results:
            visible_images: list[dict[str, Any]] = []
            compact_artifacts: list[dict[str, Any]] = []
            for image_index, result_item in enumerate(image_results, start=1):
                source_artifact = result_item.get("artifact") if isinstance(result_item.get("artifact"), dict) else result_item
                artifact_payload = source_artifact.get("payload") if isinstance(source_artifact.get("payload"), dict) else {}
                source_items = source_artifact.get("images") if isinstance(source_artifact.get("images"), list) else artifact_payload.get("images", [])
                source_items = source_items if isinstance(source_items, list) else []
                raw_image_bytes = result_item.get("image_bytes")
                image_mime = _text(result_item.get("mime_type") or source_artifact.get("mime_type") or "image/png")
                image_data_uri = _mime_data_uri(bytes(raw_image_bytes), image_mime) if isinstance(raw_image_bytes, (bytes, bytearray)) and raw_image_bytes else ""
                source_item = next((item for item in source_items if isinstance(item, dict) and _text(item.get("src") or item.get("image_data_uri") or item.get("url")).startswith("data:image/")), {})
                if not image_data_uri:
                    image_data_uri = _text(source_item.get("src") or source_item.get("image_data_uri") or source_item.get("url"))
                image_width = int(result_item.get("width") or source_artifact.get("width") or source_item.get("width") or 0)
                image_height = int(result_item.get("height") or source_artifact.get("height") or source_item.get("height") or 0)
                if not image_data_uri:
                    continue
                variant_caption = _text(source_item.get("caption") or source_item.get("title") or result_item.get("prompt") or "Иллюстрация к ответу")[:220]
                visible_images.append({
                    "src": image_data_uri,
                    "mime_type": image_mime,
                    "width": image_width,
                    "height": image_height,
                    "alt": _text(source_item.get("alt") or source_item.get("title") or f"Иллюстрация {image_index}")[:180],
                    "caption": variant_caption if len(image_results) == 1 else f"Вариант {image_index}: {variant_caption}"[:240],
                    "variant_index": int(result_item.get("variant_index") or image_index),
                })
                compact_artifacts.append({
                    "artifact_type": "image",
                    "type": "image",
                    "mime_type": image_mime,
                    "width": image_width,
                    "height": image_height,
                    "generated": not bool(result_item.get("reused")),
                    "reused": bool(result_item.get("reused")),
                    "variant_index": int(result_item.get("variant_index") or image_index),
                })
            packaged.setdefault("artifacts", []).extend(compact_artifacts)
            if visible_images:
                if not is_image_edit_operation and (
                    _text(image_intent.get("task")).lower() == "generate_image"
                    or bool(image_intent.get("dialogue_profile_request"))
                ):
                    input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
                    language = _text(input_data.get("display_language") or "").lower()
                    if bool(image_intent.get("dialogue_profile_request")) and not _profile_answer_is_substantive(answer, interpretation):
                        # Only synthesize profile prose when the Provider supplied no
                        # substantive analysis. A successful raster never authorizes
                        # replacing a complete answer with a one-line status.
                        answer = _dialogue_profile_text(interpretation, image_ready=True)
                    else:
                        status = (
                            "Изображение создано и добавлено к ответу ниже."
                            if language not in {"uk", "ua", "uk-ua", "en", "en-us", "en-gb"} else
                            "Зображення створено й додано до відповіді нижче."
                            if language in {"uk", "ua", "uk-ua"} else
                            "The image has been created and is included below."
                        )
                        answer = _merge_image_status(answer, status, operation_succeeded=True)
                    raw["answer"] = answer
                    raw["content"] = answer
                    raw["summary"] = answer[:180]
                    _sync_packaged_answer(packaged, answer, answer[:180])
                    _apr_timing_log(
                        "image_text_contract_reconciled", None,
                        mode="preserve_complete_answer_append_image_status",
                        preserved_substantive_answer=_is_substantive_answer_for_image(answer),
                        render_block_count=len(packaged.get("render_blocks") or []),
                    )
                first_artifact = image_results[0].get("artifact") if isinstance(image_results[0].get("artifact"), dict) else image_results[0]
                default_image_title = "Illustration" if len(visible_images) == 1 else f"Complementary illustrations ({len(visible_images)})"
                image_sequence_items = [item for item in presentation_sequence if isinstance(item, dict) and "image" in (item.get("output_types") or [])]

                def planned_image_step(item: dict[str, Any]) -> int:
                    try:
                        return max(1, int(item.get("step_index") or 1))
                    except (TypeError, ValueError, OverflowError):
                        return 1

                image_placement_spec = _build_image_spec(raw, interpretation, identity) or {}
                image_anchor = _text(image_placement_spec.get("anchor_text") or image_placement_spec.get("insert_after_text"))
                explicit_image_step = image_placement_spec.get("step_index")
                try:
                    explicit_image_step = max(1, int(explicit_image_step)) if explicit_image_step is not None else None
                except (TypeError, ValueError, OverflowError):
                    explicit_image_step = None
                image_is_explicit_final = image_placement_spec.get("final_output") is True
                image_sequence_item = None
                if explicit_image_step is not None:
                    image_sequence_item = next((
                        item for item in image_sequence_items
                        if planned_image_step(item) == explicit_image_step
                    ), None)
                if image_sequence_item is None and image_is_explicit_final:
                    image_sequence_item = next((item for item in image_sequence_items if item.get("final_output")), None)
                if image_sequence_item is None and not image_anchor:
                    # A generic generated image follows the first planned image
                    # scene unless the contract explicitly calls it the final
                    # output. Never force every image to the last scene.
                    image_sequence_item = next((item for item in image_sequence_items if item.get("final_output")), None)
                    if image_sequence_item is None and image_sequence_items:
                        image_sequence_item = image_sequence_items[0]

                # For an anchor without an explicit step, let the presentation
                # adapter infer the section from the sentence/heading. Assigning
                # the first image step here would override that more precise hint.
                image_step_index = explicit_image_step
                image_step_title = _text(image_placement_spec.get("step_title") or "")[:100]
                if image_sequence_item is not None:
                    planned_step = planned_image_step(image_sequence_item)
                    if image_step_index is None and (not image_anchor or image_is_explicit_final):
                        image_step_index = planned_step
                    if not image_step_title and (not image_anchor or image_is_explicit_final or explicit_image_step is not None):
                        image_step_title = _text(image_sequence_item.get("title") or default_image_title)[:100]
                if not image_step_title and not image_anchor:
                    image_step_title = default_image_title
                visible_image_payload = {
                    "kind": "generated_image_gallery" if len(visible_images) > 1 else "generated_image",
                    "artifact_type": "image",
                    "mime_type": "image/png",
                    "width": int(first_artifact.get("width") or visible_images[0].get("width") or 0),
                    "height": int(first_artifact.get("height") or visible_images[0].get("height") or 0),
                    "images": visible_images,
                    "image_count": len(visible_images),
                }
                image_block = {
                    "type": "image",
                    "renderer": get_web_renderer_registration("image").get("renderer", "GalleryBlock"),
                    "viewer": get_web_renderer_registration("image").get("viewer", "GalleryBlock"),
                    "content": "",
                    "payload": visible_image_payload,
                }
                if image_step_index is not None:
                    image_block["step_index"] = image_step_index
                if image_step_title:
                    image_block["step_title"] = image_step_title
                if image_anchor and not image_is_explicit_final:
                    image_block["anchor_text"] = image_anchor
                explicit_insert_after = _text(image_placement_spec.get("insert_after_text"))
                if explicit_insert_after and not image_is_explicit_final:
                    image_block["insert_after_text"] = explicit_insert_after
                if image_is_explicit_final or (image_sequence_item is not None and image_sequence_item.get("final_output") and not image_anchor):
                    image_block["final_output"] = True
                packaged["render_blocks"].append(image_block)

    image_operation_succeeded = bool(
        isinstance(image_result, dict)
        and image_result.get("success", True)
        and image_result.get("image_bytes")
    )
    is_completed_edit = bool(
        _text(image_intent.get("task")).lower() == "edit_image"
        or _text((image_result or {}).get("operation")).lower() == "edit"
    )
    if _text(image_intent.get("task")).lower() == "edit_image" or (image_operation_succeeded and is_completed_edit):
        edit_state = "success" if image_operation_succeeded else "failed"
        status = _image_edit_message(interpretation, edit_state)
        answer = _merge_image_status(answer, status) if edit_state == "success" else _merge_image_status(answer, status)
        _sync_packaged_answer(
            packaged,
            answer,
            "Изображение отредактировано." if edit_state == "success" else "Не удалось завершить редактирование изображения.",
        )
    elif image_operation_succeeded and not image_intent.get("image_status_request"):
        # A completed raster supplements the answer; it never replaces a useful
        # biography, research result, comparison, explanation, table, or other
        # independent deliverable. Replace only stale lifecycle/capability prose.
        language = _image_status_language(interpretation)
        if image_result.get("reused"):
            status = (
                "Готово — сохранённое изображение восстановлено из этой ветки диалога; оно показано ниже."
                if language == "ru" else
                "Готово — збережене зображення відновлено з цієї гілки діалогу; воно показане нижче."
                if language == "uk" else
                "Done — the saved image has been restored from this dialogue branch and is shown below."
            )
        else:
            status = (
                "Изображение создано и добавлено к ответу ниже."
                if language == "ru" else
                "Зображення створено й додано до відповіді нижче."
                if language == "uk" else
                "The image has been created and is included below."
            )
        answer = _merge_image_status(answer, status)
        _sync_packaged_answer(packaged, answer)
        _apr_timing_log(
            "image_text_contract_reconciled", None,
            mode="preserve_complete_answer_and_append_image_status",
            preserved_substantive_answer=_is_substantive_answer_for_image(answer),
            render_block_count=len(packaged.get("render_blocks") or []),
        )

    elif image_intent.get("image_status_request") and not image_intent.get("web_image_research_request"):
        # This request asks about a prior render, not for a new one. The status
        # fallback is allowed only when OpenAI did not already return a useful
        # answer. Previously this branch overwrote a 5k+ character research
        # answer and every renderer with a 185-character photo-status message.
        saved_output_available = bool(image_intent.get("has_saved_output_image"))
        if not saved_output_available:
            input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
            language = _text(input_data.get("display_language") or "").lower()
            if language in {"uk", "ua", "uk-ua"}:
                answer = "Вихідне фото збережене в історії діалогу, але попередня спроба редагування не завершилася, тому готового зміненого зображення немає. Я не підмінятиму його випадковою картинкою."
            elif language in {"en", "en-us", "en-gb"}:
                answer = "The source photo remains in the conversation history, but the previous edit did not finish, so there is no completed edited image yet. I will not substitute an unrelated picture."
            else:
                answer = "Исходное фото осталось в истории диалога, но предыдущая попытка редактирования не завершилась, поэтому готового изменённого изображения нет. Я не буду подменять его случайной картинкой."
            packaged["answer"] = answer
            packaged["content"] = answer
            packaged["summary"] = answer[:180]
            packaged["artifacts"] = [item for item in (packaged.get("artifacts") or []) if _text(item.get("type") or item.get("artifact_type")).lower() not in {"image", "generated_image"}]
            packaged["render_blocks"] = [{
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": answer,
                "text": answer,
            }]

    elif image_intent.get("reuse_saved_image") and not image_result:
        input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
        language = _text(input_data.get("display_language") or "").lower()
        if language in {"uk", "ua", "uk-ua"}:
            answer = "Не вдалося відновити збережене зображення з історії, тому я не підмінятиму його новою картинкою. Повторіть початковий запит, щоб створити результат заново."
        elif language in {"en", "en-us", "en-gb"}:
            answer = "I couldn’t restore the saved image from the conversation, so I won’t replace it with a new picture. Repeat the original request to generate the result again."
        else:
            answer = "Не удалось восстановить сохранённое изображение из истории, поэтому я не буду подменять его новой картинкой. Повторите исходный запрос, чтобы создать результат заново."
        packaged["answer"] = answer
        packaged["content"] = answer
        packaged["summary"] = answer[:180]
        packaged["artifacts"] = [item for item in (packaged.get("artifacts") or []) if _text(item.get("type") or item.get("artifact_type")).lower() not in {"image", "generated_image"}]
        packaged["render_blocks"] = [{
            "type": "text",
            "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
            "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
            "content": answer,
            "text": answer,
        }]

    elif (
        not visual_declined_without_plan
        and not image_task_is_missing_source
        and (image_generation_failed or (image_intent.get("wants_image") and not image_result and not image_intent.get("reuse_saved_image")))
    ):
        input_data = interpretation.get("input") if isinstance(interpretation.get("input"), dict) else {}
        language = _text(input_data.get("display_language") or "").lower()
        if language in {"uk", "ua", "uk-ua"}:
            answer = "Не вдалося створити зображення цього разу. Запит збережено в діалозі; можна повторити генерацію."
        elif language in {"en", "en-us", "en-gb"}:
            answer = "The image could not be generated this time. Your request has been saved in the conversation; you can retry the generation."
        else:
            answer = "Не удалось создать изображение в этот раз. Запрос сохранён в диалоге; можно повторить генерацию."
        answer = _merge_image_status(answer, answer)
        # `answer` above is the fallback status. Preserve any substantive Provider
        # explanation and append the honest generation failure instead of erasing it.
        provider_answer_before_failure = _text(packaged.get("answer") or raw.get("answer"))
        answer = _merge_image_status(provider_answer_before_failure, answer, operation_succeeded=False)
        _sync_packaged_answer(packaged, answer)
        packaged["artifacts"] = [item for item in (packaged.get("artifacts") or []) if _text(item.get("type") or item.get("artifact_type")).lower() not in {"image", "generated_image"}]

    video_result: dict[str, Any] | None = None
    video_generation_error = ""
    if video_generation_requested:
        def _emit_video_stage(stage: str) -> None:
            if not progress_sink:
                return
            try:
                progress_sink({
                    "type": "workflow_stage", "stage": stage, "render_type": "video",
                    "message_id": identity["message_id"], "flow_id": identity["flow_id"],
                    "scene_id": _stable_scene_id(identity),
                })
            except Exception:
                pass

        _emit_video_stage("analyzing")
        try:
            _video_user_visual_context = [
                item for item in (visual_context or [])
                if isinstance(item, dict) and not bool(item.get("internal_reference_only"))
                and _text(item.get("asset_role")).lower() != "internal_reference"
            ]
            video_result = await _execute_c_video_operation(
                video_plan, original or current_text, attachments or [], _video_user_visual_context,
                progress_callback=_emit_video_stage,
                source_language=_text((translation or {}).get("source_language") or display_language or ""),
                timeout_seconds=int(os.getenv("APRIL_VIDEO_TASK_TIMEOUT_SECONDS", "420") or 420),
                user_id=uid,
                operation_ref=_text(identity.get("message_id") or identity.get("flow_id")),
            )
        except Exception as exc:
            video_generation_error = str(exc)[:600]
            video_result = None
            _apr_timing_log(
                "c_video_operation_failed", None, action=video_action,
                error_type=type(exc).__name__, message=video_generation_error[:200],
            )
        if video_result and video_result.get("video_bytes"):
            _emit_video_stage("saving")
            language_key = str(display_language or "en").lower().split("-")[0]
            operation = _text(video_result.get("operation") or video_action)
            _duration = int(float(video_result.get("duration_seconds") or 3))
            _duration_limit = int(video_result.get("duration_limit_seconds") or 60)
            if operation == "edit":
                success_copy = {
                    "ru": "Видео обработано: операции выполнены, MP4 подготовлен и передан в хранилище артефактов April.",
                    "uk": "Відео оброблено: операції виконано, MP4 підготовлено та передано до сховища артефактів April.",
                    "en": "The video edit is rendered as an MP4 and is being saved to April's artifact storage.",
                }
            else:
                _duration = int(float(video_result.get("duration_seconds") or 3))
                _duration_limit = int(video_result.get("duration_limit_seconds") or 60)
                if video_result.get("duration_was_default") is True:
                    success_copy = {
                        "ru": f"Готово: видео длительностью {_duration} с. Вы не указали время, поэтому я создала короткий ролик на 3 с по умолчанию. Для следующего видео укажите длительность прямо в запросе, например: «создай видео на 15 секунд». Максимум для текущих настроек — {_duration_limit} с.",
                        "uk": f"Готово: відео тривалістю {_duration} с. Ви не вказали час, тому я створила короткий ролик на 3 с за замовчуванням. Для наступного відео вкажіть тривалість у запиті, наприклад: «створи відео на 15 секунд». Максимум для поточних налаштувань — {_duration_limit} с.",
                        "en": f"Done: your short video is {_duration} seconds long. No duration was specified, so I used the {_duration}-second default. For a longer clip, include the length in your request, for example: ‘create a 15-second video’. The maximum for the current settings is {_duration_limit} seconds.",
                    }
                else:
                    success_copy = {
                        "ru": f"Видео создано. Длительность — {_duration} с. April сохраняет MP4 в артефактах этого диалога.",
                        "uk": f"Відео створено. Тривалість — {_duration} с. April зберігає MP4 в артефактах цього діалогу.",
                        "en": f"Video created — {_duration} seconds. The MP4 is being saved as an artifact in this conversation.",
                    }
            _success_status = (
                "edit_success" if operation == "edit"
                else "default_success" if video_result.get("duration_was_default") is True
                else "success"
            )
            success_message = (
                _localized_video_status(language_key, _success_status, duration=_duration, limit=_duration_limit)
                or success_copy.get(language_key, success_copy["en"])
            )
            # The earlier streamed text is only a neutral pending indicator; do
            # not append it to the completed message or preserve model refusals.
            answer = success_message if video_pending else _merge_image_status(answer, success_message)
            _sync_packaged_answer(packaged, answer)
            generated_video_bytes = bytes(video_result.get("video_bytes") or b"")
            generated_video_name = _text(video_result.get("filename") or f"april-video-{identity['message_id'][-10:]}.mp4")[:240]
            generated_video_hash = hashlib.sha256(generated_video_bytes).hexdigest()
            video_asset_pointer = {
                "message_id": identity["message_id"],
                "sha256": generated_video_hash,
                "filename": generated_video_name,
                "mime_type": "video/mp4",
                "size_bytes": len(generated_video_bytes),
                "output_type": "video",
            }
            video_payload = {
                "filename": generated_video_name,
                "mime_type": "video/mp4",
                "size_bytes": len(generated_video_bytes),
                # Keep the shared VideoBlock valid through the initial
                # SceneContract pass; persistence below verifies this pointer.
                "asset_ref": dict(video_asset_pointer),
                "description": _text(original or current_text)[:600],
                "provider": _text(video_result.get("provider")),
                "model": _text(video_result.get("model")),
                "prompt_language": _text(video_result.get("prompt_language")),
                "prompt_translation_warning": _text(video_result.get("prompt_translation_warning"))[:240],
                "duration_seconds": video_result.get("duration_seconds"),
                "duration_was_default": bool(video_result.get("duration_was_default")),
                "requested_duration_seconds": video_result.get("requested_duration_seconds"),
                "duration_limit_seconds": video_result.get("duration_limit_seconds"),
                "fps": video_result.get("fps"),
                "resolution": _text(video_result.get("resolution")),
                "ratio": _text(video_result.get("ratio")),
                "audio": bool(video_result.get("audio")),
                "task_id": _text(video_result.get("task_id")),
                "operation": operation,
                "billing": video_result.get("billing") if isinstance(video_result.get("billing"), dict) else {},
                "edit_operations": video_result.get("edit_operations") if isinstance(video_result.get("edit_operations"), list) else [],
                "source_filename": next((_text(item.get("filename")) for item in (attachments or []) if isinstance(item, dict) and _text(item.get("kind")).lower() == "video"), ""),
                "insert_mode": next((
                    _text(item.get("mode")) for item in (video_result.get("edit_operations") or [])
                    if isinstance(item, dict) and _text(item.get("operation")) in {"insert_overlay", "insert_clip"}
                ), _text(video_result.get("insert_mode"))),
            }
            # C_VIDEO creates the artifact; the Premium C-ARTIFACT contract
            # converts it to the exact canonical VideoBlock inside SceneContract.
            video_block = _build_c_video_render_block(video_payload)
            packaged.setdefault("render_blocks", []).append(video_block)
            packaged.setdefault("artifacts", []).append({
                "type": "video", "artifact_type": "video", "filename": video_payload["filename"],
                "mime_type": "video/mp4", "provider": video_payload["provider"],
                "model": video_payload["model"], "duration_seconds": video_payload["duration_seconds"],
                "operation": operation, "source_room": "C_VIDEO",
            })
            raw["answer"] = answer
            raw["content"] = _text(packaged.get("content") or answer)
            raw["summary"] = _text(packaged.get("summary") or answer[:180])
            raw["internal_answer_en"] = "C_VIDEO completed the requested video operation; durable artifact storage is pending."
        else:
            language_key = str(display_language or "en").lower().split("-")[0]
            failure_copy = {
                "ru": "Не удалось выполнить операцию с видео. Готового MP4-артефакта нет; April не будет показывать фиктивную карточку. Проверьте исходный файл или подключение видеогенератора и повторите запрос.",
                "uk": "Не вдалося виконати операцію з відео. Готового MP4-артефакту немає; April не показуватиме фіктивну картку. Перевірте вихідний файл або підключення відеогенератора та повторіть запит.",
                "en": "The video operation failed. No MP4 artifact was produced, so April will not show a placeholder download card. Check the source file or video provider and retry.",
            }
            failure = _localized_video_status(language_key, "generic_failure") or failure_copy.get(language_key, failure_copy["en"])
            error_code = video_generation_error.upper()
            localized_errors = {
                "VIDEO_WALLET_INSUFFICIENT_FUNDS": {
                    "ru": "Недостаточно средств на отдельном видеобалансе. Пополните его в личном кабинете и повторите запрос.",
                    "uk": "Недостатньо коштів на окремому відеобалансі. Поповніть його в особистому кабінеті та повторіть запит.",
                    "en": "The separate video balance is too low. Top it up in your profile and retry.",
                },
                "VIDEO_WALLET_NOT_ENABLED": {
                    "ru": "Сначала подключите отдельный видеобаланс в личном кабинете.",
                    "uk": "Спочатку підключіть окремий відеобаланс в особистому кабінеті.",
                    "en": "Connect the separate video balance in your profile first.",
                },
                "MAGIC_HOUR_COMMERCIAL_RIGHTS_NOT_CONFIRMED": {
                    "ru": "Платная генерация временно выключена: на сервере ещё не подтверждены коммерческие права видеопровайдера.",
                    "uk": "Платну генерацію тимчасово вимкнено: на сервері ще не підтверджено комерційні права відеопровайдера.",
                    "en": "Paid video generation is disabled until the provider's commercial-use rights are confirmed on the server.",
                },
                "MAGIC_HOUR_TEST_ACCOUNT_NOT_ALLOWED": {
                    "ru": "Тестовый режим видео включён, но этот аккаунт не внесён в список разрешённых тестовых аккаунтов April.",
                    "uk": "Тестовий режим відео ввімкнено, але цей акаунт не внесено до списку дозволених тестових акаунтів April.",
                    "en": "Video test mode is enabled, but this April account is not on the allowed test-account list.",
                },
                "APRIL_VIDEO_TEST_COST_NOT_CONFIGURED": {
                    "ru": "Не задана тестовая расчётная ставка видеокредитов. Укажите APRIL_VIDEO_TEST_USD_PER_1000_CREDITS.",
                    "uk": "Не задано тестову розрахункову ставку відеокредитів. Вкажіть APRIL_VIDEO_TEST_USD_PER_1000_CREDITS.",
                    "en": "The test video-credit accounting rate is missing. Set APRIL_VIDEO_TEST_USD_PER_1000_CREDITS.",
                },
                "MAGIC_HOUR_API_KEY_NOT_CONFIGURED": {
                    "ru": "На сервере не настроен ключ Magic Hour.",
                    "uk": "На сервері не налаштовано ключ Magic Hour.",
                    "en": "The Magic Hour API key is not configured on the server.",
                },
                "APRIL_MAGIC_HOUR_COST_NOT_CONFIGURED": {
                    "ru": "На сервере не задана фактическая стоимость кредитов Magic Hour. Генерация остановлена, чтобы не списать неверную сумму.",
                    "uk": "На сервері не задано фактичну вартість кредитів Magic Hour. Генерацію зупинено, щоб не списати неправильну суму.",
                    "en": "The server has no verified Magic Hour credit cost. Generation is blocked to avoid charging the wrong amount.",
                },
                "MAGIC_HOUR_PROVIDER_INSUFFICIENT_CREDITS": {
                    "ru": "На балансе Magic Hour недостаточно кредитов. Пользовательский видеобаланс не будет списан за неуспешную задачу.",
                    "uk": "На балансі Magic Hour недостатньо кредитів. Користувацький відеобаланс не буде списано за невдале завдання.",
                    "en": "The Magic Hour provider balance is too low. The user's video balance is not charged for a failed job.",
                },
                "VIDEO_WALLET_AUTH_REQUIRED": {
                    "ru": "Для платной видеоперации требуется авторизованный аккаунт April.",
                    "uk": "Для платної відеооперації потрібен авторизований акаунт April.",
                    "en": "An authenticated April account is required for paid video operations.",
                },
            }
            matched_code = next((code for code in localized_errors if code in error_code), "")
            if matched_code:
                _status_by_error = {
                    "VIDEO_WALLET_INSUFFICIENT_FUNDS": "wallet_insufficient",
                    "VIDEO_WALLET_NOT_ENABLED": "wallet_not_enabled",
                    "MAGIC_HOUR_COMMERCIAL_RIGHTS_NOT_CONFIRMED": "rights_not_confirmed",
                    "MAGIC_HOUR_TEST_ACCOUNT_NOT_ALLOWED": "test_account_not_allowed",
                    "APRIL_VIDEO_TEST_COST_NOT_CONFIGURED": "test_cost_not_configured",
                    "MAGIC_HOUR_API_KEY_NOT_CONFIGURED": "api_key_missing",
                    "APRIL_MAGIC_HOUR_COST_NOT_CONFIGURED": "cost_not_configured",
                    "MAGIC_HOUR_PROVIDER_INSUFFICIENT_CREDITS": "provider_credits_insufficient",
                    "VIDEO_WALLET_AUTH_REQUIRED": "wallet_auth_required",
                }
                failure = (
                    _localized_video_status(language_key, _status_by_error.get(matched_code, ""))
                    or localized_errors[matched_code].get(language_key, localized_errors[matched_code]["en"])
                )
            elif "VIDEO_DURATION_EXPRESSION_UNSUPPORTED" in error_code:
                failure = _localized_video_status(language_key, "duration_unsupported") or {
                    "ru": "Я не смогла однозначно распознать указанную длительность. Напишите её числом и единицей, например: «15 секунд» или «1 минута». Видео не запускалось и видеобаланс не списывался.",
                    "uk": "Я не змогла однозначно розпізнати вказану тривалість. Напишіть її числом і одиницею, наприклад: «15 секунд» або «1 хвилина». Відео не запускалося, відеобаланс не списувався.",
                    "en": "I could not reliably parse that duration. Please write a number and unit, such as ‘15 seconds’ or ‘1 minute’. No video job was submitted and no Video Wallet balance was charged.",
                }.get(language_key, "Please state the duration as a number plus unit, such as 15 seconds. No video was submitted.")
            elif "VIDEO_DURATION_LIMIT_EXCEEDED" in error_code:
                _limit_match = re.search(r"max=(\d+)", error_code)
                _limit = int(_limit_match.group(1)) if _limit_match else 60
                failure = _localized_video_status(language_key, "duration_limit", limit=_limit) or {
                    "ru": f"Запрошенная длительность превышает лимит текущих настроек. Максимум для одного ролика сейчас — {_limit} с. Укажите длительность до {_limit} с; запрос не был отправлен провайдеру.",
                    "uk": f"Запитана тривалість перевищує ліміт поточних налаштувань. Максимум для одного ролика зараз — {_limit} с. Вкажіть тривалість до {_limit} с; запит не надсилався провайдеру.",
                    "en": f"The requested duration exceeds the current settings. One clip can be up to {_limit} seconds. Choose a duration of {_limit} seconds or less; the request was not sent to the provider.",
                }.get(language_key, f"The current maximum is {_limit} seconds; the request was not sent to the provider.")
            elif "MAGIC_HOUR_HTTP_402" in error_code:
                provider_restriction_copy = {
                    "ru": "Magic Hour отклонил запрос по ограничению тарифа или доступности выбранных параметров. Списание за неуспешную генерацию не производится; проверьте настройки модели и разрешения.",
                    "uk": "Magic Hour відхилив запит через обмеження тарифу або доступності вибраних параметрів. Списання за невдалу генерацію не виконується; перевірте налаштування моделі та роздільної здатності.",
                    "en": "Magic Hour rejected the request because of a plan or parameter restriction. Failed generation is not charged; check the model and resolution settings.",
                }
                failure = _localized_video_status(language_key, "provider_rejected") or provider_restriction_copy.get(language_key, provider_restriction_copy["en"])
            elif "MAGIC_HOUR_TASK_PENDING" in error_code:
                pending_copy = {
                    "ru": "Задача ещё обрабатывается у провайдера. Сумма остаётся в резерве; не отправляйте повторный запрос, чтобы не создать дубликат.",
                    "uk": "Завдання ще обробляється у провайдера. Сума залишається в резерві; не надсилайте повторний запит, щоб не створити дублікат.",
                    "en": "The provider is still processing the job. The amount remains reserved; do not submit it again, or you may create a duplicate.",
                }
                failure = _localized_video_status(language_key, "task_pending") or pending_copy.get(language_key, pending_copy["en"])
            elif "APRIL_VIDEO_GENERATION_DISABLED" in error_code:
                disabled_copy = {
                    "ru": "Генерация видео сейчас отключена в настройках сервера.",
                    "uk": "Генерацію відео зараз вимкнено в налаштуваннях сервера.",
                    "en": "Video generation is currently disabled in the server configuration.",
                }
                failure = _localized_video_status(language_key, "generation_disabled") or disabled_copy.get(language_key, disabled_copy["en"])
            # A planned prompt is not a completed render. When C_VIDEO has no MP4,
            # show the actual operation result instead of retaining model prose that
            # could be read as if a video had already been prepared.
            answer = failure
            _sync_packaged_answer(packaged, answer)
            packaged["render_blocks"] = [
                block for block in (packaged.get("render_blocks") or [])
                if str(block.get("type") or block.get("artifact_type") or "").lower() != "video"
            ]
            packaged["artifacts"] = [
                artifact for artifact in (packaged.get("artifacts") or [])
                if str(artifact.get("type") or artifact.get("artifact_type") or "").lower() != "video"
            ]
            raw["answer"] = answer
            raw["content"] = _text(packaged.get("content") or answer)
            raw["summary"] = answer[:180]
            raw["internal_answer_en"] = "C_VIDEO did not produce a video artifact."

    # Re-enter the one canonical SceneContract after all room-owned operations.
    # These values were previously referenced below without being constructed,
    # causing NameError after C_VIDEO had already returned its controlled failure.
    _scene_requested_outputs = list(
        (interpretation.get("intent") or {}).get("requested_outputs") or []
    )
    if web_delivery.get("required"):
        for _web_output in ("text", "link", *[v for v in (web_delivery.get("renderer_outputs") or []) if v in {"diagram", "table", "graph", "gallery"}]):
            if _web_output not in _scene_requested_outputs:
                _scene_requested_outputs.append(_web_output)
    normalized_blocks = prepare_render_blocks_for_room_dispatch(
        packaged.get("render_blocks") or [],
        answer=answer,
        requested_outputs=_scene_requested_outputs,
        graph_policy=graph_policy,
        current_request=_render_request_text,
    )
    normalized_blocks = _apply_presentation_sequence(normalized_blocks, answer, presentation_sequence)
    if isinstance(_april_ui_reference_gallery, dict):
        _existing_gallery_sources = {
            str((block.get("payload") or {}).get("source_kind") or "")
            for block in normalized_blocks if isinstance(block, dict) and isinstance(block.get("payload"), dict)
        }
        if "sanitized_april_ui_reference" not in _existing_gallery_sources:
            normalized_blocks.append(_april_ui_reference_gallery)
            _apr_timing_log(
                "premium_it_room_reference_gallery_attached", None,
                image_count=len((_april_ui_reference_gallery.get("payload") or {}).get("images") or []),
                renderer="GalleryBlock",
                source="allow_listed_sanitized_it_room_capture",
                image_generation_called=False,
                live_screen_claim=False,
            )
    response = MachineResponse(
        answer=answer,
        content=_text(packaged.get("content") or answer),
        response=_text(packaged.get("content") or answer),
        summary=_text(packaged.get("summary") or answer[:180]),
        render_blocks=normalized_blocks,
        artifacts=list(packaged.get("artifacts") or []),
        metadata={
            **dict(provider_metadata or {}),
            "provider_retries": int(provider_metadata.get("provider_retries") or 0),
            "provider_output_limit": int(provider_metadata.get("provider_output_limit") or 12000),
            "local_clarification": bool(provider_metadata.get("local_clarification")),
        },
    )
    _turn_candidates = []
    for _turn_source in (
        dialogue_context.get("selected_pairs") or [],
        dialogue_context.get("recent_exchange_window") or [],
        dialogue_thread_context.get("recent_steps") or [],
        [dialogue_context.get("anchor")] if isinstance(dialogue_context.get("anchor"), dict) else [],
    ):
        if not isinstance(_turn_source, list):
            continue
        for _turn_item in _turn_source:
            if not isinstance(_turn_item, dict):
                continue
            _turn_value = _turn_item.get("turn_index", _turn_item.get("turn"))
            try:
                if _turn_value is not None:
                    _turn_candidates.append(int(_turn_value))
            except (TypeError, ValueError, OverflowError):
                pass
    turn_index = max(_turn_candidates, default=-1) + 1
    route_meta = dict(request.routing or {})
    safe_visual_context = _strip_inline_binary([
        item for item in (visual_context or [])
        if isinstance(item, dict) and not bool(item.get("internal_reference_only"))
        and _text(item.get("asset_role")).lower() != "internal_reference"
    ])
    result = _build_scene(
        response,
        identity,
        interpretation,
        turn_index,
        route_meta,
    )
    scene_contract = result.get("scene_contract") if isinstance(result.get("scene_contract"), dict) else {}
    output_asset_refs: list[dict[str, Any]] = []
    durable_asset_payloads: list[dict[str, Any]] = []
    generated_asset_saved = False
    output_asset_persist_started = time.perf_counter()

    # Save code/file output as a separately versioned asset paired to this turn.
    # A visible CodeBlock remains in SceneContract; this binary/text asset lets
    # later CONTINUE requests retrieve the exact source rather than its summary.
    requested_outputs = set(str(x).lower() for x in (interpretation.get("intent") or {}).get("requested_outputs", []))
    code_blocks = [block for block in normalized_blocks if isinstance(block, dict) and str(block.get("type") or "").lower() == "code"]
    render_file_blocks = [
        block for block in normalized_blocks
        if isinstance(block, dict) and str(block.get("type") or block.get("artifact_type") or "").lower()
        in {"file", "document", "text_file", "code_file", "pdf", "spreadsheet", "presentation"}
    ]
    video_asset_ref: dict[str, Any] | None = None
    video_asset_persist_failed = False
    seen_source_hashes: set[str] = set()
    if isinstance(video_result, dict):
        generated_video_bytes = video_result.get("video_bytes")
        generated_video_bytes = bytes(generated_video_bytes) if isinstance(generated_video_bytes, (bytes, bytearray)) else b""
        if not generated_video_bytes:
            video_result = None
            video_asset_persist_failed = True
            video_generation_error = "C_VIDEO returned no MP4 bytes."
        elif len(generated_video_bytes) > 25 * 1024 * 1024:
            video_result = None
            video_asset_persist_failed = True
            video_generation_error = "C_VIDEO MP4 exceeds the 25 MiB durable-asset limit."
        else:
            generated_video_name = _text(video_result.get("filename") or f"april-video-{identity['message_id'][-10:]}.mp4")
            generated_video_hash = hashlib.sha256(generated_video_bytes).hexdigest()
            video_asset_ref = _save_premium_asset(
                uid, identity["message_id"], filename=generated_video_name, content=generated_video_bytes,
                mime_type="video/mp4", kind="video", asset_role="april_output", output_type="video",
                metadata={
                    "source_type": "premium_c_video_" + _text(video_result.get("operation") or video_action),
                    "operation": _text(video_result.get("operation") or video_action),
                    "edit_operations": video_result.get("edit_operations") if isinstance(video_result.get("edit_operations"), list) else [],
                    "provider": _text(video_result.get("provider")),
                    "model": _text(video_result.get("model")),
                    "duration_seconds": video_result.get("duration_seconds"),
                    "fps": video_result.get("fps"),
                    "resolution": _text(video_result.get("resolution")),
                    "ratio": _text(video_result.get("ratio")),
                    "task_id": _text(video_result.get("task_id")),
                    "billing": video_result.get("billing") if isinstance(video_result.get("billing"), dict) else {},
                },
            )
            valid_video_ref = bool(
                isinstance(video_asset_ref, dict)
                and _text(video_asset_ref.get("message_id")) == _text(identity.get("message_id"))
                and re.fullmatch(r"[a-f0-9]{64}", _text(video_asset_ref.get("sha256")), re.I)
                and int(video_asset_ref.get("size_bytes") or 0) == len(generated_video_bytes)
            )
            if valid_video_ref:
                output_asset_refs.append(video_asset_ref)
                generated_asset_saved = True
                durable_asset_payloads.append({
                    "kind": "video", "mime_type": "video/mp4", "asset_role": "april_output",
                    "output_type": "video", "filename": generated_video_name,
                    "message_id": identity["message_id"], "size_bytes": len(generated_video_bytes),
                    "sha256": generated_video_hash,
                    "content_base64": base64.b64encode(generated_video_bytes).decode("ascii"),
                    "source_type": "premium_c_video_" + _text(video_result.get("operation") or video_action),
                    "operation": _text(video_result.get("operation") or video_action),
                    "edit_operations": video_result.get("edit_operations") if isinstance(video_result.get("edit_operations"), list) else [],
                    "provider": _text(video_result.get("provider")),
                    "model": _text(video_result.get("model")),
                    "prompt_language": _text(video_result.get("prompt_language")),
                    "prompt_translation_warning": _text(video_result.get("prompt_translation_warning"))[:240],
                    "duration_seconds": video_result.get("duration_seconds"),
                    "fps": video_result.get("fps"), "resolution": _text(video_result.get("resolution")),
                    "ratio": _text(video_result.get("ratio")), "prompt": _text(video_result.get("prompt"))[:1200],
                    "task_id": _text(video_result.get("task_id")),
                })
            else:
                video_result = None
                video_asset_ref = None
                video_asset_persist_failed = True
                video_generation_error = "Premium video asset store could not persist a verified owner-bound MP4 reference."

    # Persist generated/edited images as Premium message-bound assets. The inline
    # GalleryBlock remains unchanged for the current response; these sidecars keep
    # the exact raster available to subsequent turns. Verified static-map rasters
    # are intentionally excluded because they are provider-owned route imagery.
    image_asset_refs: list[dict[str, Any]] = []
    image_asset_persist_failures = 0
    for image_index, image_item in enumerate(image_results[:8], 1):
        if not isinstance(image_item, dict):
            continue
        if world_map_image_result and image_item is world_map_image_result:
            continue
        if _text(image_item.get("provider")).lower() in {"google_static_maps", "google_maps_static"} or image_item.get("world_map_passthrough"):
            continue
        image_bytes = image_item.get("image_bytes")
        image_bytes = bytes(image_bytes) if isinstance(image_bytes, (bytes, bytearray)) else b""
        if not image_bytes or len(image_bytes) > 25 * 1024 * 1024:
            image_asset_persist_failures += 1
            continue
        image_mime = _text(image_item.get("mime_type") or "image/png").split(";", 1)[0].lower()
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            image_mime = "image/png"
            image_ext = "png"
        elif image_bytes.startswith(b"\xff\xd8\xff"):
            image_mime = "image/jpeg"
            image_ext = "jpg"
        elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
            image_mime = "image/webp"
            image_ext = "webp"
        elif image_mime == "image/gif" and image_bytes.startswith((b"GIF87a", b"GIF89a")):
            image_ext = "gif"
        else:
            image_asset_persist_failures += 1
            continue
        image_hash = hashlib.sha256(image_bytes).hexdigest()
        if image_hash in seen_source_hashes:
            continue
        try:
            image_width = max(0, int(image_item.get("width") or 0))
        except (TypeError, ValueError, OverflowError):
            image_width = 0
        try:
            image_height = max(0, int(image_item.get("height") or 0))
        except (TypeError, ValueError, OverflowError):
            image_height = 0
        try:
            image_variant_index = max(1, int(image_item.get("variant_index") or image_index))
        except (TypeError, ValueError, OverflowError):
            image_variant_index = image_index
        image_name = _text(image_item.get("filename") or f"april-image-{identity['message_id'][-10:]}-{image_index}.{image_ext}")
        image_prompt = _text(image_item.get("prompt") or image_item.get("caption") or image_item.get("alt"))[:1600]
        try:
            saved_image_ref = _save_premium_asset(
                uid, identity["message_id"], filename=image_name, content=image_bytes,
                mime_type=image_mime, kind="image", asset_role="april_output", output_type="image",
                metadata={
                    "source_type": "premium_image_reuse" if image_item.get("reused") else "premium_image_generation",
                    "operation": _text(image_item.get("operation") or image_intent.get("image_operation") or "generate"),
                    "provider": _text(image_item.get("provider")),
                    "model": _text(image_item.get("model")),
                    "prompt": image_prompt,
                    "width": image_width, "height": image_height,
                    "variant_index": image_variant_index,
                    "reused": bool(image_item.get("reused")),
                    "source_message_id": _text(image_item.get("source_message_id"))[:120],
                },
            )
        except Exception as _image_asset_error:
            saved_image_ref = None
            _apr_timing_log("premium_image_asset_persist_error", None, error=type(_image_asset_error).__name__)
        valid_image_ref = bool(
            isinstance(saved_image_ref, dict)
            and _text(saved_image_ref.get("message_id")) == _text(identity.get("message_id"))
            and re.fullmatch(r"[a-f0-9]{64}", _text(saved_image_ref.get("sha256")), re.I)
            and int(saved_image_ref.get("size_bytes") or 0) == len(image_bytes)
            and _text(saved_image_ref.get("kind")).lower() == "image"
        )
        if not valid_image_ref:
            image_asset_persist_failures += 1
            continue
        seen_source_hashes.add(image_hash)
        image_asset_refs.append(saved_image_ref)
        output_asset_refs.append(saved_image_ref)
        generated_asset_saved = True
        durable_asset_payloads.append({
            "kind": "image", "mime_type": image_mime, "asset_role": "april_output",
            "output_type": "image", "filename": image_name,
            "message_id": identity["message_id"], "size_bytes": len(image_bytes),
            "sha256": image_hash, "content_base64": base64.b64encode(image_bytes).decode("ascii"),
            "source_type": "premium_image_reuse" if image_item.get("reused") else "premium_image_generation",
            "prompt": image_prompt, "width": image_width, "height": image_height,
            "variant_index": image_variant_index,
            "reused": bool(image_item.get("reused")),
        })
    if image_results:
        _apr_timing_log(
            "premium_image_asset_persist", None,
            image_count=len(image_results), saved_count=len(image_asset_refs),
            failed_count=image_asset_persist_failures,
            durable_payloads=sum(1 for item in durable_asset_payloads if item.get("kind") == "image"),
        )

    should_persist_code = bool(
        (interpretation.get("intent") or {}).get("wants_code")
        or (interpretation.get("intent") or {}).get("wants_file")
        or code_blocks or render_file_blocks
    )
    if should_persist_code:
        for block_index, block in enumerate(code_blocks[:4], 1):
            extracted = _source_code_from_block(block)
            if not extracted:
                continue
            code_text, language, extension = extracted
            code_bytes = code_text.encode("utf-8")
            source_hash = hashlib.sha256(code_bytes).hexdigest()
            if source_hash in seen_source_hashes:
                continue
            seen_source_hashes.add(source_hash)
            filename = _text(block.get("filename")) or f"april-output-{identity['message_id'][-10:]}-{block_index}.{extension}"
            if not filename.lower().endswith(f".{extension.lower()}"):
                filename = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", filename) + f".{extension}"
            code_mimes = {
                "py": "text/x-python", "js": "text/javascript", "ts": "text/typescript",
                "tsx": "text/typescript", "jsx": "text/javascript", "json": "application/json",
                "html": "text/html", "css": "text/css", "sql": "application/sql",
                "sh": "text/x-shellscript", "yml": "application/yaml", "xml": "application/xml",
                "md": "text/markdown",
            }
            code_mime = code_mimes.get(extension.lower(), "text/plain; charset=utf-8")
            saved_ref = _save_premium_asset(uid, identity["message_id"], filename=filename, content=code_bytes,
                mime_type=code_mime, kind="text_file", asset_role="april_output", output_type="code",
                metadata={"source_type": "april_generated", "language": language})
            if saved_ref:
                saved_ref["metadata"] = {**(saved_ref.get("metadata") or {}), "language": language}
                output_asset_refs.append(saved_ref)
            # Sidecars are a cache; retain exact generated source in the same durable
            # USER↔APRIL pair so it survives container replacement. Cap large payloads.
            if len(code_bytes) <= 25 * 1024 * 1024:
                durable_asset_payloads.append({
                    "kind": "text_file", "mime_type": code_mime, "asset_role": "april_output",
                    "output_type": "code", "filename": filename, "message_id": identity["message_id"],
                    "size_bytes": len(code_bytes), "sha256": source_hash, "language": language,
                    "content_base64": base64.b64encode(code_bytes).decode("ascii"),
                })

        # TableBlock is a view, not a downloadable file. For an explicit Premium
        # file request, materialize a genuine XLSX workbook and persist its exact
        # bytes before FileDeliveryBlock can be emitted. This is never a CSV rename.
        if "file" in requested_outputs:
            for table_index, table_block in enumerate(
                [item for item in normalized_blocks if isinstance(item, dict)
                 and str(item.get("type") or item.get("artifact_type") or "").lower() in {"table", "table_data"}][:8],
                1,
            ):
                try:
                    table_payload = table_block.get("payload") if isinstance(table_block.get("payload"), dict) else {}
                    table_source = dict(table_block)
                    table_source.update(table_payload)
                    workbook_bytes = table_payload_to_xlsx_bytes(table_source)
                    title = _text(table_source.get("title") or table_source.get("caption") or "April table")
                    filename = _safe_xlsx_filename(table_source.get("filename") or title)
                    source_hash = hashlib.sha256(workbook_bytes).hexdigest()
                    if source_hash in seen_source_hashes:
                        continue
                    saved_ref = _save_premium_asset(
                        uid, identity["message_id"], filename=filename, content=workbook_bytes,
                        mime_type=XLSX_MIME, kind="file", asset_role="april_output", output_type="file",
                        metadata={"source_type": "table_xlsx_export", "sheet_count": 1 + len(table_source.get("additional_sheets") or [])},
                    )
                    if not saved_ref:
                        continue
                    seen_source_hashes.add(source_hash)
                    output_asset_refs.append(saved_ref)
                    generated_asset_saved = True
                    durable_asset_payloads.append({
                        "kind": "file", "mime_type": XLSX_MIME, "asset_role": "april_output",
                        "output_type": "file", "filename": filename, "message_id": identity["message_id"],
                        "size_bytes": len(workbook_bytes), "sha256": source_hash,
                        "content_base64": base64.b64encode(workbook_bytes).decode("ascii"),
                        "source_type": "table_xlsx_export",
                    })
                except Exception as exc:
                    _apr_timing_log("table_xlsx_materialization_failed", None,
                        table_index=table_index, error_code=_text(type(exc).__name__),
                        reason=_text(exc)[:180])

        # Persist explicit file artifacts as actual bytes/text, not only as a
        # caption in JSONB. CSV sources are accepted only as import material and
        # are converted to XLSX; a .csv is never saved or exposed to Premium users.
        file_output_candidates = list(raw_artifacts or []) + render_file_blocks
        for artifact_index, artifact in enumerate(file_output_candidates[:10], 1):
            if not isinstance(artifact, dict):
                continue
            artifact_type = _text(artifact.get("type") or artifact.get("artifact_type") or artifact.get("kind")).lower()
            if artifact_type not in {"file", "document", "text_file", "code_file", "pdf", "spreadsheet", "presentation", "unknown"}:
                continue
            payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
            if not payload and isinstance(artifact.get("spec"), dict):
                payload = artifact["spec"]
            filename = _text(artifact.get("filename") or artifact.get("name") or payload.get("filename") or payload.get("name") or f"april-output-{identity['message_id'][-10:]}-{artifact_index}.txt")
            mime = _text(artifact.get("mime_type") or artifact.get("content_type") or payload.get("mime_type") or payload.get("content_type") or "text/plain")
            body_value = artifact.get("content") or artifact.get("text") or artifact.get("code") or payload.get("content") or payload.get("text") or payload.get("code")
            file_bytes = b""
            text_content = ""
            if isinstance(body_value, str) and body_value.strip():
                text_content = body_value
                file_bytes = body_value.encode("utf-8")
            encoded = (artifact.get("file_base64") or artifact.get("content_base64") or artifact.get("base64") or artifact.get("b64_json")
                       or payload.get("file_base64") or payload.get("content_base64") or payload.get("base64") or payload.get("b64_json"))
            data_uri = artifact.get("data_uri") or artifact.get("file_data_uri") or payload.get("data_uri") or payload.get("file_data_uri")
            try:
                if isinstance(data_uri, str) and data_uri.startswith("data:") and ";base64," in data_uri:
                    header, b64 = data_uri.split(",", 1)
                    file_bytes = base64.b64decode(b64, validate=True)
                    mime = header[5:].split(";", 1)[0] or mime
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
                elif isinstance(encoded, str) and encoded:
                    file_bytes = base64.b64decode(encoded, validate=True)
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
            except Exception:
                file_bytes = b""
            is_csv_source = filename.lower().endswith(".csv") or "csv" in mime.lower()
            if is_csv_source:
                try:
                    csv_source = text_content or file_bytes.decode("utf-8-sig")
                    workbook_bytes = csv_text_to_xlsx_bytes(csv_source, title=filename.rsplit("/", 1)[-1])
                    file_bytes = workbook_bytes
                    filename = _safe_xlsx_filename(filename)
                    mime = XLSX_MIME
                    text_content = ""
                except Exception:
                    # A malformed CSV is intentionally not exposed as a download.
                    continue
            if not file_bytes or len(file_bytes) > 10 * 1024 * 1024:
                continue
            source_hash = hashlib.sha256(file_bytes).hexdigest()
            if source_hash in seen_source_hashes:
                continue
            seen_source_hashes.add(source_hash)
            saved_ref = _save_premium_asset(uid, identity["message_id"], filename=filename, content=file_bytes,
                mime_type=mime, kind="text_file" if (mime.startswith("text/") or text_content) else "file",
                asset_role="april_output", output_type="file",
                metadata={"source_type": "april_generated"})
            if saved_ref:
                output_asset_refs.append(saved_ref)
            if len(file_bytes) <= 25 * 1024 * 1024:
                durable_asset_payloads.append({
                    "kind": "text_file" if (mime.startswith("text/") or text_content) else "file",
                    "mime_type": mime, "asset_role": "april_output", "output_type": "file",
                    "filename": filename, "message_id": identity["message_id"],
                    "size_bytes": len(file_bytes), "sha256": source_hash,
                    "content_base64": base64.b64encode(file_bytes).decode("ascii"),
                })

        # Plain narrative/document exports use TXT. Code and structured tables
        # have already taken their language-native and XLSX paths above.
        if "file" in requested_outputs and not ({"table", "code", "graph", "diagram", "formula"} & requested_outputs) \
            and not code_blocks and not any(
                isinstance(item, dict) and str(item.get("type") or item.get("artifact_type") or "").lower() in {"table", "table_data"}
                for item in normalized_blocks
            ) and not any(str(ref.get("output_type") or "").lower() == "file" for ref in output_asset_refs):
            txt = str(answer or "").strip()
            if txt:
                txt_bytes = txt.encode("utf-8")
                txt_name = f"april-answer-{identity['message_id'][-8:]}.txt"
                txt_hash = hashlib.sha256(txt_bytes).hexdigest()
                if txt_hash not in seen_source_hashes:
                    txt_ref = _save_premium_asset(
                        uid, identity["message_id"], filename=txt_name, content=txt_bytes,
                        mime_type="text/plain; charset=utf-8", kind="text_file",
                        asset_role="april_output", output_type="file",
                        metadata={"source_type": "plain_text_export"},
                    )
                    if txt_ref:
                        seen_source_hashes.add(txt_hash)
                        output_asset_refs.append(txt_ref)
                        generated_asset_saved = True
                        durable_asset_payloads.append({
                            "kind": "text_file", "mime_type": "text/plain; charset=utf-8",
                            "asset_role": "april_output", "output_type": "file", "filename": txt_name,
                            "message_id": identity["message_id"], "size_bytes": len(txt_bytes),
                            "sha256": txt_hash, "content_base64": base64.b64encode(txt_bytes).decode("ascii"),
                            "source_type": "plain_text_export",
                        })

    _apr_timing_log("output_asset_persist", output_asset_persist_started,
        generated_asset_saved=generated_asset_saved, output_asset_refs=len(output_asset_refs),
        durable_asset_payloads=len(durable_asset_payloads),
        durable_asset_bytes=sum(int(item.get("size_bytes") or 0) for item in durable_asset_payloads))

    # Make the current Scene carry asset pointers and retrieval evidence as well
    # as the renderer blocks; no data URI or private file bytes enter the Scene.
    scene_contract = result.get("scene_contract") if isinstance(result.get("scene_contract"), dict) else {}
    plan_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    requested_for_delivery = list(plan_intent.get("requested_outputs") or request.requested_outputs or [])
    if plan_intent.get("wants_copy") and "copy" not in requested_for_delivery:
        requested_for_delivery.append("copy")
    if plan_intent.get("wants_file") and "file" not in requested_for_delivery:
        requested_for_delivery.append("file")
    source_render_blocks = scene_contract.get("render_blocks") or result.get("render_blocks") or response.render_blocks or []
    if isinstance(video_asset_ref, dict) and video_asset_ref.get("sha256"):
        video_block_found = False
        for candidate_block in source_render_blocks:
            if not isinstance(candidate_block, dict):
                continue
            if str(candidate_block.get("type") or candidate_block.get("artifact_type") or "").lower() != "video":
                continue
            video_payload = candidate_block.get("payload") if isinstance(candidate_block.get("payload"), dict) else {}
            video_payload["asset_ref"] = {
                key: video_asset_ref.get(key)
                for key in ("message_id", "sha256", "filename", "mime_type", "size_bytes", "output_type")
                if video_asset_ref.get(key) is not None
            }
            video_payload["size_bytes"] = video_asset_ref.get("size_bytes")
            candidate_block["payload"] = video_payload
            candidate_block["filename"] = video_asset_ref.get("filename")
            candidate_block["mime_type"] = "video/mp4"
            video_block_found = True
        if not video_block_found:
            source_render_blocks = list(source_render_blocks) + [_build_c_video_render_block({
                "filename": video_asset_ref.get("filename"),
                "mime_type": "video/mp4",
                "size_bytes": video_asset_ref.get("size_bytes"),
                "asset_ref": {
                    key: video_asset_ref.get(key)
                    for key in ("message_id", "sha256", "filename", "mime_type", "size_bytes", "output_type")
                    if video_asset_ref.get(key) is not None
                },
                "duration_seconds": video_result.get("duration_seconds") if isinstance(video_result, dict) else None,
                "operation": video_result.get("operation") if isinstance(video_result, dict) else "generate",
                "edit_operations": video_result.get("edit_operations", []) if isinstance(video_result, dict) else [],
                "description": _text(interpretation.get("current_request") or original or current_text)[:600],
            })]
    elif video_generation_requested:
        source_render_blocks = [
            block for block in source_render_blocks
            if str(block.get("type") or block.get("artifact_type") or "").lower() != "video"
        ]
    if video_asset_persist_failed:
        # A provider result is not a user-visible success until the MP4 has a
        # durable, owner-bound artifact reference. Keep the chat and memory honest.
        language_key = str(display_language or "en").lower().split("-")[0]
        persist_failure_copy = {
            "ru": "C_VIDEO подготовил MP4, но April не смогла сохранить его в хранилище артефактов. Поэтому файл не прикреплён к сообщению. Проверьте доступность базы данных и хранилища, затем повторите запрос.",
            "uk": "C_VIDEO підготував MP4, але April не змогла зберегти його у сховищі артефактів. Тому файл не прикріплено до повідомлення. Перевірте доступність бази даних і сховища, потім повторіть запит.",
            "en": "C_VIDEO produced an MP4, but April could not persist it in artifact storage. The file is therefore not attached to this message. Check database and asset-store availability, then retry.",
        }
        answer = _localized_video_status(language_key, "persist_failed") or persist_failure_copy.get(language_key, persist_failure_copy["en"])
        response.answer = answer
        response.content = answer
        response.summary = answer[:180]
        response.response = answer
        response.artifacts = [
            item for item in (response.artifacts or [])
            if str(item.get("type") or item.get("artifact_type") or "").lower() != "video"
        ]
        result["answer"] = answer
        result["content"] = answer
        result["summary"] = answer[:180]
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = answer[:180]
        raw["internal_answer_en"] = "The video was generated but could not be saved as a durable Premium artifact."
        result["artifacts"] = [
            item for item in (result.get("artifacts") or [])
            if str(item.get("type") or item.get("artifact_type") or "").lower() != "video"
        ]
        source_render_blocks = [
            block for block in source_render_blocks
            if str(block.get("type") or block.get("artifact_type") or "").lower() != "video"
        ]
        text_block = next((block for block in source_render_blocks if isinstance(block, dict) and
            str(block.get("type") or block.get("artifact_type") or "").lower() in
            {"text", "markdown", "message", "message_text", "answer"}), None)
        if text_block is None:
            text_block = {"type": "text", "artifact_type": "text", "renderer": "MessageTextBlock", "viewer": "MessageTextBlock"}
            source_render_blocks.insert(0, text_block)
        text_block["content"] = answer
        text_block["text"] = answer
    source_render_blocks = attach_copy_block(source_render_blocks, requested_for_delivery, answer)
    delivery_blocks, attached_file_blocks = attach_file_delivery_blocks(
        source_render_blocks,
        output_asset_refs,
        requested_for_delivery,
        file_delivery_mode=str(plan_intent.get("file_delivery_mode") or "with_inline"),
        language=str(display_language or "en"),
        message_id=str(identity.get("message_id") or ""),
        require_persisted_asset=True,
    )
    file_delivery_failed = "file" in {str(x).lower() for x in requested_for_delivery} and not attached_file_blocks
    if file_delivery_failed:
        failure_notices = {
            "ru": "Не удалось сформировать и сохранить файл для скачивания. Поэтому я не показываю фиктивную ссылку. Содержимое созданного артефакта остаётся в сообщении.",
            "uk": "Не вдалося сформувати й зберегти файл для завантаження. Тому я не показую фіктивне посилання. Вміст створеного артефакту залишається в повідомленні.",
            "ua": "Не вдалося сформувати й зберегти файл для завантаження. Тому я не показую фіктивне посилання. Вміст створеного артефакту залишається в повідомленні.",
            "en": "I could not generate and persist a downloadable file, so I am not showing a fake link. The created artifact remains in the message.",
        }
        failure_notice = failure_notices.get(str(display_language or "en").lower().split("-")[0], failure_notices["en"])
        text_block = next((b for b in delivery_blocks if isinstance(b, dict) and str(b.get("type") or b.get("artifact_type") or "").lower() in {"text", "markdown", "message", "message_text", "answer"}), None)
        if text_block is None:
            text_block = {"type": "text", "artifact_type": "text", "renderer": "MessageTextBlock", "viewer": "MessageTextBlock"}
            delivery_blocks.insert(0, text_block)
        text_block["content"] = failure_notice
        text_block["text"] = failure_notice
        answer = failure_notice
        response.answer = failure_notice
        response.content = failure_notice
        response.summary = failure_notice
        response.response = failure_notice
        result["answer"] = failure_notice
        result["content"] = failure_notice
        result["summary"] = failure_notice
    elif attached_file_blocks and str(plan_intent.get("file_delivery_mode") or "").lower() != "file_only":
        # Use the sanitized text renderer as the canonical chat bubble, so a
        # provider's stale CSV/sandbox claim cannot survive beside the real file.
        text_block = next((b for b in delivery_blocks if isinstance(b, dict) and str(b.get("type") or b.get("artifact_type") or "").lower() in {"text", "markdown", "message", "message_text", "answer"}), None)
        if isinstance(text_block, dict):
            synchronized_text = _text(text_block.get("content") or text_block.get("text") or answer)
            if synchronized_text:
                answer = synchronized_text
                response.answer = synchronized_text
                response.content = synchronized_text
                response.summary = synchronized_text
                response.response = synchronized_text
                result["answer"] = synchronized_text
                result["content"] = synchronized_text
                result["summary"] = synchronized_text
    _apr_timing_log("premium_file_delivery_contract", None,
        requested=("file" in {str(x).lower() for x in requested_for_delivery}),
        status="delivered" if attached_file_blocks else ("failed_no_verified_asset" if file_delivery_failed else "not_requested"),
        delivered_count=len(attached_file_blocks),
        delivered_names=[_text((b.get("payload") or {}).get("filename")) for b in attached_file_blocks if isinstance(b, dict)])
    if delivery_blocks:
        scene_contract["render_blocks"] = delivery_blocks
        result["render_blocks"] = delivery_blocks
        response.render_blocks = delivery_blocks
        if attached_file_blocks and str(plan_intent.get("file_delivery_mode") or "").lower() == "file_only":
            notice_block = next((b for b in delivery_blocks if str(b.get("type") or "").lower() == "text"), {})
            notice = str(notice_block.get("content") or "The file is ready.")
            fallback_notice = _text(provider_metadata.get("local_history_fallback_notice"))
            if fallback_notice:
                notice = fallback_notice
                if isinstance(notice_block, dict):
                    notice_block["content"] = notice
                    notice_block["text"] = notice
            answer = notice
            response.answer = notice
            response.content = notice
            response.summary = notice
            response.response = notice
            result["answer"] = notice
            result["content"] = notice
            result["summary"] = notice
        # When a CSV is folded into a TableBlock's second XLSX worksheet,
        # synchronize the top-level answer with the corrected visible text.
        # This keeps the chat bubble, persisted answer, and SceneContract aligned.
        has_table_details_sheet = False
        for delivery_block in delivery_blocks:
            block_type = str(delivery_block.get("type") or delivery_block.get("artifact_type") or "").lower()
            if block_type != "table":
                continue
            table_payload = delivery_block.get("payload") if isinstance(delivery_block.get("payload"), dict) else {}
            additional_sheets = delivery_block.get("additional_sheets")
            if not isinstance(additional_sheets, list) or not additional_sheets:
                additional_sheets = table_payload.get("additional_sheets")
            if isinstance(additional_sheets, list) and additional_sheets:
                has_table_details_sheet = True
                break
        if has_table_details_sheet:
            text_block = next(
                (b for b in delivery_blocks if str(b.get("type") or b.get("artifact_type") or "").lower() in {"text", "markdown", "message", "message_text", "answer"}),
                {},
            )
            synchronized_text = str(text_block.get("content") or answer)
            answer = synchronized_text
            response.answer = synchronized_text
            response.content = synchronized_text
            response.summary = synchronized_text
            response.response = synchronized_text
            result["answer"] = synchronized_text
            result["content"] = synchronized_text
            result["summary"] = synchronized_text
    scene_meta = scene_contract.get("metadata") if isinstance(scene_contract.get("metadata"), dict) else {}
    scene_meta["dialogue_assets"] = {
        "user_inputs": attachment_refs,
        "april_outputs": output_asset_refs,
        "pairing": {"user_id": uid, "dialog_id": identity["dialog_id"], "conversation_id": identity["conversation_id"], "message_id": identity["message_id"], "interpretation_id": identity["interpretation_id"]},
    }
    scene_contract["metadata"] = scene_meta
    result["scene_contract"] = scene_contract

    response_memory_record = (
        raw.get("dialogue_memory_record") if isinstance(raw.get("dialogue_memory_record"), dict)
        else ((raw.get("metadata") or {}).get("dialogue_memory_record") if isinstance(raw.get("metadata"), dict) else {})
    )
    if not isinstance(response_memory_record, dict):
        response_memory_record = {}
    inherited_work_branch = (
        dialogue_context.get("active_work_branch")
        if dialogue_context.get("hot_work_followup") and isinstance(dialogue_context.get("active_work_branch"), dict)
        else {}
    )
    active_work_record = build_active_work_branch_record(
        user_text=original or current_text,
        april_text=answer,
        summary=_text(response_memory_record.get("summary") or raw.get("summary") or answer[:180]),
        topic=_text(response_memory_record.get("topic") or response_memory_record.get("title")),
        message_id=identity["message_id"],
        dialog_id=identity["dialog_id"],
        conversation_id=identity["conversation_id"],
        relation=_text(dialogue_context.get("relation") or "NEW"),
        inherited_branch=inherited_work_branch,
        intent=interpretation,
        requested_outputs=list(request.requested_outputs),
        render_blocks=list(response.render_blocks or []),
        artifacts=list(response.artifacts or []),
    )

    # Persist a compact, stable topic→branch trail beside the already-existing
    # dialogue pair. The binary/artifact payload remains in the established asset
    # columns; this index contains descriptions and references only.
    response_summary = _text(
        response_memory_record.get("summary") or raw.get("summary")
        or response.summary or answer
    )[:640]
    dialogue_thread = dict(dialogue_thread_context)
    if _text(dialogue_context.get("relation")).upper() == "CONTINUE":
        thread_topic = _text(dialogue_thread.get("topic") or dialogue_context.get("active_topic") or original or current_text)
    else:
        thread_topic = _text(
            response_memory_record.get("topic") or response_memory_record.get("title")
            or dialogue_thread.get("topic") or original or current_text
        )
    last_action = _text(
        ((interpretation.get("intent") or {}).get("task"))
        or ((interpretation.get("intent") or {}).get("action"))
        or dialogue_thread.get("last_action")
    )[:100]
    current_step = {
        "message_id": _text(identity.get("message_id"))[:120],
        "user_request": _text(original or current_text)[:240],
        "answer_summary": response_summary[:280],
        "topic_id": _text(dialogue_thread.get("topic_id"))[:120],
        "branch_id": _text(dialogue_thread.get("branch_id"))[:120],
        "relation": _text(dialogue_context.get("relation") or "NEW").upper()[:32],
        "requested_outputs": [_text(value)[:40] for value in list(request.requested_outputs or [])[:8] if _text(value)],
    }
    recent_steps = [
        item for item in (dialogue_thread.get("recent_steps") or [])
        if isinstance(item, dict)
        and _text(item.get("message_id")) != _text(identity.get("message_id"))
    ][-5:]
    recent_steps.append(current_step)
    artifact_index = [
        dict(item) for item in (dialogue_thread.get("artifact_index") or [])
        if isinstance(item, dict)
    ]
    for item in (attachment_refs or [])[:12]:
        descriptor = _dialogue_thread_asset_descriptor(item, "user_input")
        if descriptor:
            artifact_index.append(descriptor)
    for item in (output_asset_refs or [])[:12]:
        descriptor = _dialogue_thread_asset_descriptor(item, "april_output")
        if descriptor:
            artifact_index.append(_apply_artifact_revision_lineage(
                descriptor, transition_analysis=transition_analysis, dialogue_thread=dialogue_thread,
                identity=identity, current_request=original or current_text,
            ))
    for item in (response.artifacts or [])[:12]:
        descriptor = _dialogue_thread_asset_descriptor(item, "april_output")
        if descriptor:
            artifact_index.append(_apply_artifact_revision_lineage(
                descriptor, transition_analysis=transition_analysis, dialogue_thread=dialogue_thread,
                identity=identity, current_request=original or current_text,
            ))
    for item in (response.render_blocks or [])[:12]:
        descriptor = _dialogue_thread_asset_descriptor(item, "render_block")
        if descriptor:
            artifact_index.append(_apply_artifact_revision_lineage(
                descriptor, transition_analysis=transition_analysis, dialogue_thread=dialogue_thread,
                identity=identity, current_request=original or current_text,
            ))
    unique_artifacts = []
    seen_artifacts = set()
    for item in artifact_index:
        artifact_identity = _text(
            item.get("asset_id") or item.get("artifact_id") or item.get("id")
            or item.get("ref") or item.get("url") or item.get("filename") or item.get("name") or item.get("title")
        )
        source_identity = _text(item.get("source_message_id") or item.get("asset_message_id"))
        artifact_key = (
            artifact_identity or source_identity,
            source_identity,
            _text(item.get("source_item_path")),
            _text(item.get("artifact_family") or item.get("asset_role") or item.get("kind")
                  or item.get("type") or item.get("artifact_type") or item.get("output_type")),
            _text(item.get("revision_chain_id") or item.get("revision_number")),
        )
        if artifact_key != ("", "", "", "", "") and artifact_key not in seen_artifacts:
            seen_artifacts.add(artifact_key)
            unique_artifacts.append(item)
    prior_branch_summary = _text(dialogue_thread.get("branch_summary"))
    last_step_summary = (
        f"Последний шаг: {_text(original or current_text)[:160]} → {response_summary[:260]}"
    )
    branch_parts = [thread_topic] if thread_topic else []
    if prior_branch_summary and prior_branch_summary.casefold() not in thread_topic.casefold():
        branch_parts.append(prior_branch_summary)
    if not prior_branch_summary or last_step_summary.casefold() not in prior_branch_summary.casefold():
        branch_parts.append(last_step_summary)
    branch_summary = " — ".join(part for part in branch_parts if part)[:640]
    if len(branch_summary) >= 620:
        # Keep the topic root and latest development visible when accumulated
        # summaries would otherwise cut the newest continuation off at the end.
        branch_summary = f"{thread_topic} — {last_step_summary}"[:640]
    dialogue_thread.update({
        "schema": "april_dialogue_thread_v1",
        "topic": thread_topic[:240],
        "branch_summary": branch_summary,
        "topic_id": _text(dialogue_thread.get("topic_id"))[:120],
        "branch_id": _text(dialogue_thread.get("branch_id"))[:120],
        "topic_origin_message_id": _text(
            dialogue_thread.get("topic_origin_message_id") or identity.get("message_id")
        )[:120],
        "origin_message_id": _text(
            dialogue_thread.get("origin_message_id") or dialogue_thread.get("topic_origin_message_id")
            or identity.get("message_id")
        )[:120],
        "parent_message_id": _text(dialogue_thread.get("parent_message_id"))[:120],
        "last_message_id": _text(identity.get("message_id"))[:120],
        "last_action": last_action,
        "request_summary": _text(original or current_text)[:320],
        "response_summary": response_summary[:480],
        "recent_steps": recent_steps[-6:],
        "question_sequence": list(dialogue_thread.get("question_sequence") or [])[:8],
        "artifact_index": unique_artifacts[-80:],
        "topic_context_manifest": dict(dialogue_thread.get("topic_context_manifest") or {}),
    })
    # The response record is copied before enrichment so the provider's raw
    # response metadata object is not mutated in-place.
    response_memory_record = dict(response_memory_record)
    response_memory_record.update({
        "topic": thread_topic[:240],
        "summary": response_summary[:640],
        "topic_id": dialogue_thread["topic_id"],
        "branch_id": dialogue_thread["branch_id"],
        "topic_origin_message_id": dialogue_thread["topic_origin_message_id"],
        "origin_message_id": dialogue_thread["origin_message_id"],
        "parent_message_id": dialogue_thread["parent_message_id"],
        "last_message_id": dialogue_thread["last_message_id"],
        "last_action": last_action,
        "recent_steps": recent_steps[-6:],
        "artifact_index": unique_artifacts[-80:],
        "topic_context_manifest": dict(dialogue_thread.get("topic_context_manifest") or {}),
        "dialogue_transition_analysis": transition_analysis,
        "dialogue_thread": dialogue_thread,
    })
    structured_request = _strip_inline_binary({
        "request_id": request.request_id,
        "goal": request.goal,
        "intent": dict(request.intent),
        "conversation": dict(request.conversation),
        "memory": dict(request.memory),
        "dialogue_thread": dialogue_thread,
        "visual_context": safe_visual_context,
        "attachments": list(attachments or []),
        "attachment_index": attachment_index,
        "available_tools": list(request.available_tools),
        "requested_outputs": list(request.requested_outputs),
        "required_competencies": list(request.required_competencies),
        "required_artifacts": list(request.required_artifacts),
        "routing": dict(request.routing),
        "constraints": dict(request.constraints),
    })
    # Keep Google Maps provider results ephemeral: the live client receives the
    # GalleryBlock and route/place details, while persistent history stores only
    # the user's own route/query plus a fresh Google Maps deep link.
    persisted_answer = response.answer
    persisted_render_blocks = list(
        (
            result.get("scene_contract")
            if isinstance(result.get("scene_contract"), dict)
            else {}
        ).get("render_blocks")
        or result.get("render_blocks")
        or response.render_blocks
        or []
    )
    persisted_artifacts = list(response.artifacts or [])
    persisted_scene_contract = deepcopy(result.get("scene_contract") or {})
    if isinstance(world_navigation_result, dict):
        try:
            from blocks.C_WORLD_ROOM import build_persistence_safe_turn
            safe_world_turn = build_persistence_safe_turn(world_navigation_result, display_language)
            persisted_answer = safe_world_turn["answer"]
            persisted_render_blocks = safe_world_turn["render_blocks"]
            persisted_artifacts = []
            if isinstance(persisted_scene_contract, dict):
                persisted_scene_contract["answer"] = persisted_answer
                persisted_scene_contract["content"] = persisted_answer
                persisted_scene_contract["render_blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["artifacts"] = []
        except Exception as _world_history_sanitize_error:
            persisted_answer = "Карта или результаты поиска были показаны в сообщении; данные Google Maps не сохраняются в историю."
            persisted_render_blocks = [{
                "type": "text", "renderer": "MessageTextBlock", "viewer": "MessageTextBlock",
                "content": persisted_answer,
            }]
            persisted_artifacts = []
            if isinstance(persisted_scene_contract, dict):
                persisted_scene_contract["answer"] = persisted_answer
                persisted_scene_contract["content"] = persisted_answer
                persisted_scene_contract["render_blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["artifacts"] = []
            _apr_timing_log("world_history_sanitize_fallback", None, error=type(_world_history_sanitize_error).__name__)

    structured_response = _strip_inline_binary({
        "answer": persisted_answer,
        "content": persisted_answer,
        "summary": persisted_answer[:180],
        "render_blocks": persisted_render_blocks,
        "saved_artifact_sources": (
            build_memory_artifact_sources(source_render_blocks)
            if attached_file_blocks and str(plan_intent.get("file_delivery_mode") or "").lower() == "file_only"
            else []
        ),
        "artifacts": persisted_artifacts,
        "metadata": dict(response.metadata or {}),
        "scene_contract": persisted_scene_contract,
        "generated_asset_saved": generated_asset_saved,
        "asset_refs": {
            "source_inputs": attachment_refs,
            "april_outputs": output_asset_refs,
        },
        "dialogue_memory_record": response_memory_record,
        "dialogue_thread": dialogue_thread,
        "dialogue_transition_analysis": transition_analysis,
        **({"active_work_branch": active_work_record} if active_work_record else {}),
    })

    pair_save_started = time.perf_counter()
    saved = save_dialogue_pair(
        uid,
        original or current_text,
        persisted_answer,
        created_at=message_created_at,
        turn_index=turn_index,
        user_en=current_text,
        april_en=(persisted_answer if isinstance(world_navigation_result, dict) else (_text(raw.get("internal_answer_en")) or answer)),
        language=display_language,
        relation=_text(dialogue_context.get("relation") or "NEW"),
        dialog_id=identity["dialog_id"],
        conversation_id=identity["conversation_id"],
        message_id=identity["message_id"],
        interpretation_id=identity["interpretation_id"],
        structured_request=structured_request,
        structured_response=structured_response,
        asset_payloads=durable_asset_payloads,
    )
    pair_save_ms = round((time.perf_counter() - pair_save_started) * 1000, 1)
    _apr_timing_log("dialogue_pair_persist", saved=bool(saved), elapsed_ms=pair_save_ms,
        answer_chars=len(answer), structured_request_fields=len(structured_request),
        structured_response_fields=len(structured_response), render_blocks=len(response.render_blocks or []),
        artifacts=len(response.artifacts or []), durable_asset_payloads=len(durable_asset_payloads))

    video_database_persist_failed = bool(video_asset_ref and not saved)
    if video_database_persist_failed:
        # Retrieval is database-authorized and owner-bound. A sidecar file alone
        # is not enough to publish a playable artifact when its dialogue row was
        # not committed successfully.
        language_key = str(display_language or "en").lower().split("-")[0]
        persist_failure_copy = {
            "ru": "MP4 был создан, но база данных не подтвердила сохранение артефакта. April не прикрепляет недоступную ссылку. Проверьте подключение PostgreSQL и повторите генерацию.",
            "uk": "MP4 було створено, але база даних не підтвердила збереження артефакту. April не додає недоступне посилання. Перевірте підключення PostgreSQL і повторіть генерацію.",
            "en": "The MP4 was generated, but the database did not confirm artifact persistence. April will not attach an inaccessible link. Check PostgreSQL connectivity and retry the generation.",
        }
        answer = _localized_video_status(language_key, "persist_failed") or persist_failure_copy.get(language_key, persist_failure_copy["en"])
        response.answer = answer
        response.content = answer
        response.summary = answer[:180]
        response.response = answer
        response.artifacts = [
            item for item in (response.artifacts or [])
            if str(item.get("type") or item.get("artifact_type") or "").lower() != "video"
        ]
        delivery_blocks = [
            block for block in (delivery_blocks or [])
            if str(block.get("type") or block.get("artifact_type") or "").lower() != "video"
        ]
        scene_contract["render_blocks"] = delivery_blocks
        scene_contract["content"] = answer
        scene_contract["answer"] = answer
        result["render_blocks"] = delivery_blocks
        result["scene_contract"] = scene_contract
        result["answer"] = answer
        result["content"] = answer
        result["summary"] = answer[:180]
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = answer[:180]
        raw["internal_answer_en"] = "The MP4 was generated but the database did not confirm the durable artifact record."
        response.render_blocks = delivery_blocks
        video_asset_ref = None
        output_asset_refs = [
            ref for ref in output_asset_refs
            if str(ref.get("output_type") or "").lower() != "video"
        ]
        attachment_refs = list(attachment_refs or [])
        if isinstance(scene_contract.get("metadata"), dict):
            dialogue_assets = scene_contract["metadata"].get("dialogue_assets")
            if isinstance(dialogue_assets, dict):
                dialogue_assets["april_outputs"] = output_asset_refs

    result.update(
        {
            "april_id": uid,
            "conversation_id": identity["conversation_id"],
            "dialog_id": identity["dialog_id"],
            "message_id": identity["message_id"],
            "interpretation_id": identity["interpretation_id"],
            "flow_id": identity["flow_id"],
            "processor_version": PROCESSOR_VERSION,
            "display_language": display_language,
            "internal_language": "en",
            "translation": translation or {},
            "memory_window_hours": 24,
            "memory_relation": dialogue_context.get("relation"),
            "memory_pair_count": int(dialogue_context.get("search", {}).get("total_pairs") or 0),
            "memory_selected_count": len(dialogue_context.get("selected_pairs") or []),
            "memory_saved": saved,
            "dialogue_assets_restored": [
                {key: value for key, value in item.items() if not str(key).startswith("_")}
                for item in restored_assets if isinstance(item, dict)
            ],
            "generated_asset_saved": generated_asset_saved,
            "video_generated": bool(video_asset_ref and video_asset_ref.get("sha256") and saved),
            "video_asset_ref": ({key: video_asset_ref.get(key) for key in ("message_id", "sha256", "filename", "mime_type", "size_bytes", "output_type") if video_asset_ref.get(key) is not None} if video_asset_ref else None),
            "dialogue_asset_refs": {"source_inputs": attachment_refs, "april_outputs": output_asset_refs},
            "interpretation": interpretation,
            "route": result.get("scene_contract", {}).get("metadata", {}).get("route", {}),
        }
    )
    _apr_timing_log("execute_total", pipeline_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")), message_key=_apr_diag_ref(identity.get("message_id")),
        relation=dialogue_context.get("relation"), answer_chars=len(answer), saved=bool(saved),
        provider_ms=provider_ms, restored_assets=len(restored_assets or []))
    return result


__all__ = ["execute", "PROCESSOR_VERSION", "CANONICAL_ROUTE"]

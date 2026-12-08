#!/usr/bin/env python3
"""Rig physical/optical declarations (rig_config v1): rigs/<rig_id>/rig.yml.

One implementation of the parity rules, so Citrus, Orange and Palette never compute them
differently (rules: rigs/README.md, schema: schemas/rig_config.v1.schema.json).

  python3 rigconfig.py rigs/omnifin0/rig.yml     validate; print derived values and the physical digest

Every physical field is either a declared value or the string "unknown". A product with any
unknown factor is "unknown"; it never falls back to a default.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent
RIGS = REPO / "rigs"
UNKNOWN = "unknown"

PROJECTION_ENUMS = {
    "projection_mode": ("front", "rear"),
    "projector_mount": ("table", "ceiling"),
    "projector_firmware_flip": ("none", "horizontal", "vertical", "both"),
}
CAMERA_ENUMS = {"viewing_side": ("dorsal", "ventral")}
# The camera has no such node (e.g. HB-20000-SB has no ReverseX/ReverseY): it cannot flip, parity +1.
NOT_SUPPORTED = "not_supported_by_firmware"
ROTATIONS = (0, 90, 180, 270)
PARITIES = (1, -1, UNKNOWN)
HANDEDNESS = ("preserved", "reflected", UNKNOWN)

# The fields whose change bumps rig_geometry_revision (rigs/<id>/revisions.json pins their digest).
PROJECTION_PHYSICAL = ("projection_mode", "projector_mount", "projector_mount_rotation_deg_about_optical_axis",
                       "projector_firmware_flip", "optical_mirror_count")
CAMERA_PHYSICAL = ("viewing_side", "optical_mirror_count", "reverse_x", "reverse_y", "rotation_deg")
# Projector menu state that changes where or how the canvas lands (README "Projector settings").
# Vocabulary is the BenQ X3100i menu; position_effective is what is applied (the menu may say "auto").
PROJECTOR_SETTINGS_ENUMS = {
    "position_menu": ("auto", "front", "front_ceiling", "rear", "rear_ceiling"),
    "position_effective": ("front", "front_ceiling", "rear", "rear_ceiling"),
    "aspect_ratio": ("auto", "4:3", "16:9"),
    "upscaling_4k": ("on", "off"),
}
PROJECTOR_SETTINGS_RANGES = {"keystone_h": (-30, 30), "keystone_v": (-30, 30), "digital_zoom_percent": (80, 100)}
PROJECTOR_SETTINGS = tuple(PROJECTOR_SETTINGS_ENUMS) + tuple(PROJECTOR_SETTINGS_RANGES)
# Optional picture settings (Picture menu): they change how bright the canvas is, not where it lands.
# Physical when present; a rig that omits them keeps its digest. None = no upper bound stated.
PROJECTOR_PICTURE_RANGES = {"brightness": (0, 100), "contrast": (0, 100), "sharpness": (0, None),
                            # rev 15, from the manual's menu table: HDR Brightness -2..2, Noise Reduction 0-15
                            "hdr_brightness": (-2, 2), "noise_reduction": (0, 15)}
# Optional, as the menu names them (e.g. HDMI-1, User): the projector keeps a picture mode per input, so
# the input selects which picture settings apply (events.yml e4/e5, 2026-11-10). Physical when present.
PROJECTOR_PICTURE_TEXT = ("input_source", "picture_mode")
# Optional colour and light settings (Picture > Advanced Color Settings, Display > HDMI Settings). They set
# the canvas's colour and level response, not where it lands. Physical when present (rev 13).
PROJECTOR_PICTURE_ENUMS = {
    "gamma": ("1.8", "2.0", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "benq", "native"),
    "color_temperature": ("normal", "cool", "warm", "native"),
    "light_source_mode": ("normal", "eco", "dynamic"),
    "hdmi_signal_format": ("auto", "limited", "full"),
    # rev 15: Game & Pic > Details Adjustment and Auto Game Mode (which can switch the picture mode on a game
    # signal), Installation > Test Pattern (on replaces the canvas). Reset is an action, not a state.
    "details_adjustment": ("off", "low", "high"),
    "auto_game_mode": ("on", "off"),
    "test_pattern": ("on", "off"),
}
# Groups of integers: {key: (lo, hi)}, hi None = no range stated in the manual.
PROJECTOR_PICTURE_GROUPS = {
    "color_temperature_tuning": {"r_gain": (0, 200), "g_gain": (0, 200), "b_gain": (0, 200),
                                 "r_offset": (0, 511), "g_offset": (0, 511), "b_offset": (0, 511)},
    "white_balance": {"r_gain": (0, None), "g_gain": (0, None), "b_gain": (0, None)},
}
# Color Management, per primary: {hue, saturation, gain}, integers with no range stated in the manual.
PRIMARIES = ("red", "green", "blue", "cyan", "magenta", "yellow")
PRIMARY_KEYS = ("hue", "saturation", "gain")
PROJECTOR_PICTURE = (tuple(PROJECTOR_PICTURE_RANGES) + PROJECTOR_PICTURE_TEXT + tuple(PROJECTOR_PICTURE_ENUMS)
                     + tuple(PROJECTOR_PICTURE_GROUPS) + ("color_management",))
# Optional, per projection path: projector settings that change how it powers on, which input it shows or
# how it identifies itself, not the light on the canvas. Outside the physical digest: changing one needs no
# revision, but goes in the events ledger. auto_power_off: "disable" or minutes.
PROJECTOR_OPERATION_ENUMS = {
    "qs02_media_streaming": ("on", "off"),
    "quick_auto_search": ("on", "off"),
    "direct_power_on": ("on", "off"),
    "high_altitude": ("on", "off"),
    "hdmi_edid": ("enhanced", "standard"),
    "hdmi_equalizer": ("auto", "1", "2", "3", "4", "5"),   # rev 15; HDMI signal over long cables, not the light
}
AUTO_POWER_OFF = ("disable", 3, 10, 15, 20, 25, 30)
FIRMWARE_KEYS = ("system", "scaler", "mcu")
# BenQ Projector Position -> net firmware mirroring (BenQ convention; the manual does not state it).
POSITION_FLIP = {"front": "none", "rear": "horizontal", "front_ceiling": "both", "rear_ceiling": "vertical"}
# Optional; recorded for the deferred parallax model, consumed by no runtime today.
CAMERA_NOMINAL = ("height_above_gel_mm", "optical_axis_tilt_from_nadir_deg")
# Optional, per projection path: the canvas point straight above the lens front glass (not where the
# optical axis lands) and the lens-glass-to-film height. Physical when present; consumed by nothing yet.
PROJECTION_NOMINAL = ("lens_nadir_canvas_px", "lens_nadir_uncertainty_px", "lens_glass_to_film_mm")
# Optional, per projection path: the video mode the host drives the projector at. Canvas pixels are in this
# width x height; Citrus refuses START when the live output mode differs. Physical when present.
DISPLAY_MODE_KEYS = ("width_px", "height_px", "refresh_rate_hz")
# display_mode.refresh_rate_hz must be within this of a whole multiple of stimulus_render_rate_hz
# (the same tolerance Citrus applies to the live mode).
RENDER_RATE_TOLERANCE_HZ = 0.05
# Optional room_orientation (README "Room orientation"): canvas axes in the operator's frame, standing at
# the door looking at the rig from above.
ROOM_DIRECTIONS = ("toward_operator", "away_from_operator", "operator_left", "operator_right")
ROOM_AXES = {"toward_operator": "depth", "away_from_operator": "depth", "operator_left": "width",
             "operator_right": "width"}
CANVAS_DIRECTIONS = ("canvas_plus_x", "canvas_minus_x", "canvas_plus_y", "canvas_minus_y")
ROOM_KEYS = ("canvas_minus_x", "canvas_minus_y", "projector_offset_toward", "evidence")
# Optional media_stack (README "Media stack"): the layers light crosses from the projector to the fish.
MEDIA = ("air", "water", "acrylic", "polystyrene", "glass", "film", "other")
LAYER_PHYSICAL = ("medium", "part_id", "thickness_mm", "refractive_index")
LAYER_KEYS = ("id",) + LAYER_PHYSICAL + ("refractive_index_source", "evidence")
ARENA_OVERRIDES = ("part_id", "thickness_mm", "refractive_index")
STACK_ASSUMPTIONS = ("fish_eye_height_above_dish_floor_mm",)
STACK_KEYS = ("air_between_film_and_fish", "layers", "arenas", "assumptions", "support", "evidence", "derived")
# Optional media_stack.support: the dish hangs from a fixed datum (winglets on the holder rim) instead of
# resting on the layers below it, and fill_layer (a layer between the film and the dish) takes up the rest.
# holder_top_above_film_mm is the datum's height above the film's fish-side face (a rig fact); the dish
# floor is that minus the dish's own seat-to-floor drop, which the consumer derives per arena from the dish
# in it (Citrus: dish_floor_above_image_plane_mm). dish_floor_above_film_mm is LEGACY (omnifin0 rev 14 only):
# still accepted so v1 documents stay valid, but do not declare it in new revisions. One of the two is required.
SUPPORT_HEIGHTS = ("holder_top_above_film_mm", "dish_floor_above_film_mm")
SUPPORT_PHYSICAL = SUPPORT_HEIGHTS + ("fill_layer",)
SUPPORT_KEYS = SUPPORT_PHYSICAL + ("evidence",)
SUM_TOLERANCE_MM = 0.0005
# Optional imaging_configurations (README "Imaging configurations"): which support, seat and screen a
# rig can be built with, measured from one reference face. Geometric heights only; z_eff is the
# consumer's, named here by formula id. Needs media_stack (its layer and arena ids).
IMAGING_KEYS = ("reference_face", "seats", "configurations", "allowed_arena_assignments", "evidence")
REFERENCE_PHYSICAL = ("id", "top_of_layer", "refocus_tolerance_mm")
REFERENCE_KEYS = REFERENCE_PHYSICAL + ("evidence",)
SEAT_TYPES = ("winglet_hang", "flat_rest")
SEAT_PHYSICAL = ("seat_type", "height_above_reference_mm", "max_body_diameter_mm", "max_footprint_diameter_mm")
SEAT_KEYS = SEAT_PHYSICAL + ("evidence",)
SCREEN_CARRIERS = ("rig_layer", "dish", "dish_insert")
SCREEN_KEYS = ("carried_by", "layer_id", "height_above_reference_mm")
# carried_by dish_insert only (rev 18): the hardware_library part lying on the dish floor that carries the screen.
SCREEN_INSERT_KEYS = SCREEN_KEYS + ("part_id",)
SUPPORT_LAYER_KEYS = ("id", "part_id")
LAYER_SOURCES = ("media_stack", None)
Z_EFF_FORMULAS = ("paraxial_flat_layers_v1",)
CONFIG_PHYSICAL = ("seat", "support_layers", "screen", "under_screen_layers", "layers_from", "dish_seat_types",
                   "placement_tolerance_mm", "z_eff_formula")
CONFIG_KEYS = CONFIG_PHYSICAL + ("evidence",)
LAYER_ID = re.compile(r"^[a-z0-9_]+$")
PART_ID = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _product(factors: list[Any]) -> int | str:
    if any(f == UNKNOWN for f in factors):
        return UNKNOWN
    p = 1
    for f in factors:
        p *= f
    return p


def _mirror_parity(count: Any) -> int | str:
    return UNKNOWN if count == UNKNOWN else (-1 if count % 2 else 1)


def _flag_parity(flag: Any) -> int | str:
    if flag == UNKNOWN:
        return UNKNOWN
    return -1 if flag is True else 1   # False or NOT_SUPPORTED


def canvas_space_parity(path: dict[str, Any]) -> int | str:
    """The canvas as it lands on the dish seen from above, relative to citrus.display_canvas_px as
    scanned out with an unreflected xrandr output. Rotations (projector_mount, mount rotation) are +1."""
    mode = {"front": 1, "rear": -1}.get(path["projection_mode"], UNKNOWN)
    flip = {"none": 1, "horizontal": -1, "vertical": -1, "both": 1}.get(path["projector_firmware_flip"], UNKNOWN)
    return _product([mode, flip, _mirror_parity(path["optical_mirror_count"])])


def recorded_space_parity(camera: dict[str, Any]) -> int | str:
    """camera.recorded_px relative to the dish seen from above. rotation_deg is +1."""
    side = {"dorsal": 1, "ventral": -1}.get(camera["viewing_side"], UNKNOWN)
    return _product([side, _mirror_parity(camera["optical_mirror_count"]),
                     _flag_parity(camera["reverse_x"]), _flag_parity(camera["reverse_y"])])


def handedness(recorded: int | str, canvas: int | str) -> str:
    """Expected handedness of a camera.recorded_px -> citrus.display_canvas_px homography."""
    p = _product([recorded, canvas])
    return p if p == UNKNOWN else ("preserved" if p == 1 else "reflected")


def arena_layers(stack: dict[str, Any], arena: str) -> list[dict[str, Any]]:
    """The stack's layers with one arena's overrides applied."""
    overrides = (stack.get("arenas") or {}).get(arena) or {}
    return [{**layer, **(overrides.get(layer["id"]) or {})} for layer in stack["layers"]]


def _between(layers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The layers strictly between the film and the fish's water."""
    film = next(i for i, layer in enumerate(layers) if layer["medium"] == "film")
    return layers[film + 1:-1]


def resolve_support(layers: list[dict[str, Any]], support: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The layers with support.fill_layer's thickness filled in, when it is unknown and the support height
    and every other layer between the film and the fish's water are known."""
    datum = (support or {}).get("dish_floor_above_film_mm", UNKNOWN)
    if datum == UNKNOWN:
        return layers
    between = _between(layers)
    fill = [layer for layer in between if layer["id"] == support.get("fill_layer")]
    others = [layer["thickness_mm"] for layer in between if layer["id"] != support.get("fill_layer")]
    if len(fill) != 1 or fill[0]["thickness_mm"] != UNKNOWN or UNKNOWN in others:
        return layers
    rest = round(datum - sum(others), 3)
    return [{**layer, "thickness_mm": rest} if layer is fill[0] else layer for layer in layers]


def eye_to_film(layers: list[dict[str, Any]], eye_height: Any, support: dict[str, Any] | None = None) -> dict[str, Any]:
    """Distance from the film's fish-side face to the fish eye, which sits eye_height above the floor of
    the last layer (the water it swims in). Layers between film and that water count whole.

    eye_to_film_mm is the geometric sum; with a declared support height it is that height plus the eye
    height, which equals the sum whenever the layers are known (validate checks) and needs no dish base.
    eye_to_film_paraxial_mm is the distance a film feature would have if every layer were the eye's
    medium, n_eye * sum(t_i / n_i): with flat parallel layers and small angles, the visual angle at the
    eye of a feature at lateral offset x is x / that distance."""
    layers = resolve_support(layers, support)
    between, eye_medium = _between(layers), layers[-1]
    datum = (support or {}).get("dish_floor_above_film_mm", UNKNOWN)
    thicknesses = [layer["thickness_mm"] for layer in between] + [eye_height]
    if eye_height != UNKNOWN and datum != UNKNOWN:
        geometric = round(datum + eye_height, 3)
    elif UNKNOWN in thicknesses:
        return {"eye_to_film_mm": UNKNOWN, "eye_to_film_paraxial_mm": UNKNOWN}
    else:
        geometric = round(sum(thicknesses), 3)
    if UNKNOWN in thicknesses:
        return {"eye_to_film_mm": geometric, "eye_to_film_paraxial_mm": UNKNOWN}
    indices = [layer["refractive_index"] for layer in between] + [eye_medium["refractive_index"]]
    if UNKNOWN in indices:
        return {"eye_to_film_mm": geometric, "eye_to_film_paraxial_mm": UNKNOWN}
    n_eye = eye_medium["refractive_index"]
    paraxial = n_eye * sum(layer["thickness_mm"] / layer["refractive_index"] for layer in between) + eye_height
    return {"eye_to_film_mm": geometric, "eye_to_film_paraxial_mm": round(paraxial, 3)}


def derived_media_stack(stack: dict[str, Any]) -> dict[str, Any]:
    eye = (stack.get("assumptions") or {}).get("fish_eye_height_above_dish_floor_mm", UNKNOWN)
    return {arena: eye_to_film(arena_layers(stack, arena), eye, stack.get("support")) for arena in stack["arenas"]}


def derived(doc: dict[str, Any]) -> dict[str, Any]:
    paths = {pid: canvas_space_parity(p) for pid, p in doc["projection_paths"].items()}
    cams = {}
    for serial, cam in doc["cameras"].items():
        rec = recorded_space_parity(cam)
        # Per projection path, not per arena: which canvas region a camera sees is Citrus's
        # registered geometry, not a rig fact.
        cams[serial] = {"recorded_space_parity": rec,
                        "expected_camera_to_canvas_handedness": {pid: handedness(rec, v) for pid, v in paths.items()}}
    out = {"projection_paths": {pid: {"canvas_space_parity": v} for pid, v in paths.items()}, "cameras": cams}
    if "media_stack" in doc:
        out["media_stack"] = derived_media_stack(doc["media_stack"])
    return out


def physical_fields(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "rig_id": doc["rig_id"],
        "projection_paths": {pid: {**{k: p[k] for k in PROJECTION_PHYSICAL},
                                   "projector_settings": {k: p["projector_settings"][k]
                                                          for k in PROJECTOR_SETTINGS + PROJECTOR_PICTURE
                                                          if k in p["projector_settings"]},
                                   **({"nominal_geometry": p["nominal_geometry"]} if "nominal_geometry" in p else {}),
                                   **({"display_mode": p["display_mode"]} if "display_mode" in p else {}),
                                   **({"stimulus_render_rate_hz": p["stimulus_render_rate_hz"]}
                                      if "stimulus_render_rate_hz" in p else {})}
                             for pid, p in doc["projection_paths"].items()},
        "cameras": {s: {**{k: c[k] for k in CAMERA_PHYSICAL},
                        **({"nominal_geometry": c["nominal_geometry"]} if "nominal_geometry" in c else {})}
                    for s, c in doc["cameras"].items()},
        # Optional, so a rig without one keeps its digest. Evidence, sources and derived do not bump.
        **({"media_stack": {
            "air_between_film_and_fish": doc["media_stack"]["air_between_film_and_fish"],
            "layers": [{k: layer[k] for k in ("id",) + LAYER_PHYSICAL if k in layer}
                       for layer in doc["media_stack"]["layers"]],
            "arenas": doc["media_stack"]["arenas"],
            "assumptions": doc["media_stack"].get("assumptions", {}),
            **({"support": {k: doc["media_stack"]["support"][k] for k in SUPPORT_PHYSICAL
                            if k in doc["media_stack"]["support"]}} if "support" in doc["media_stack"] else {}),
        }} if "media_stack" in doc else {}),
        **({"room_orientation": {k: doc["room_orientation"][k] for k in ROOM_KEYS[:3]}}
           if "room_orientation" in doc else {}),
        **({"imaging_configurations": imaging_physical(doc["imaging_configurations"])}
           if "imaging_configurations" in doc else {}),
    }


def imaging_physical(ic: dict[str, Any]) -> dict[str, Any]:
    """imaging_configurations without its evidence: everything else is physical."""
    return {
        "reference_face": {k: ic["reference_face"][k] for k in REFERENCE_PHYSICAL},
        "seats": {sid: {k: seat[k] for k in SEAT_PHYSICAL} for sid, seat in ic["seats"].items()},
        "configurations": {cid: {k: c[k] for k in CONFIG_PHYSICAL} for cid, c in ic["configurations"].items()},
        "allowed_arena_assignments": ic["allowed_arena_assignments"],
    }


def physical_digest(doc: dict[str, Any]) -> str:
    canon = json.dumps(physical_fields(doc), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()


def orientation_fields(doc: dict[str, Any]) -> dict[str, Any]:
    """The physical fields an orientation attestation rests on: how the projector and cameras are
    mounted and set (not picture settings, nominal geometry or the media stack) and room_orientation."""
    return {
        "rig_id": doc["rig_id"],
        "projection_paths": {pid: {**{k: p[k] for k in PROJECTION_PHYSICAL},
                                   "projector_settings": {k: p["projector_settings"][k] for k in PROJECTOR_SETTINGS}}
                             for pid, p in doc["projection_paths"].items()},
        "cameras": {s: {k: c[k] for k in CAMERA_PHYSICAL} for s, c in doc["cameras"].items()},
        "room_orientation": {k: (doc.get("room_orientation") or {}).get(k, UNKNOWN) for k in ROOM_KEYS[:3]},
    }


def orientation_digest(doc: dict[str, Any]) -> str:
    """sha256 of orientation_fields; a rig event `attested` pins it, and lapses when it changes."""
    canon = json.dumps(orientation_fields(doc), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()


def _count_ok(v: Any) -> bool:
    return v == UNKNOWN or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)


def _evidence_errors(where: str, ev: Any) -> list[str]:
    if not isinstance(ev, dict):
        return [f"{where}.evidence: missing"]
    errs = [f"{where}.evidence.{k}: missing or empty" for k in ("note", "declared_by") if not ev.get(k)]
    if not (isinstance(ev.get("declared_at"), str) and DATE.match(ev["declared_at"])):
        errs.append(f"{where}.evidence.declared_at: quoted YYYY-MM-DD required")
    return errs


def _projector_settings_errors(where: str, p: dict[str, Any]) -> list[str]:
    ps = p.get("projector_settings")
    where = f"{where}.projector_settings"
    if not isinstance(ps, dict):
        return [f"{where}: required (every key, unknown allowed)"]
    extra = sorted(set(ps) - set(PROJECTOR_SETTINGS) - set(PROJECTOR_PICTURE))
    errs = [f"{where}: unexpected keys {extra}"] if extra else []
    for k, allowed in PROJECTOR_SETTINGS_ENUMS.items():
        if ps.get(k) not in allowed + (UNKNOWN,):
            errs.append(f"{where}.{k}: one of {allowed + (UNKNOWN,)}")
    for k, (lo, hi) in PROJECTOR_SETTINGS_RANGES.items():
        v = ps.get(k)
        if not (v == UNKNOWN or (isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi)):
            errs.append(f"{where}.{k}: integer {lo}..{hi} or unknown")
    for k, (lo, hi) in PROJECTOR_PICTURE_RANGES.items():
        v = ps.get(k, UNKNOWN)
        if not (v == UNKNOWN or (isinstance(v, int) and not isinstance(v, bool) and lo <= v
                                 and (hi is None or v <= hi))):
            bound = f"{lo}..{hi}" if hi is not None else f">= {lo}"
            errs.append(f"{where}.{k}: optional; integer {bound} or unknown")
    for k in PROJECTOR_PICTURE_TEXT:
        if k in ps and not (isinstance(ps[k], str) and ps[k].strip()):
            errs.append(f"{where}.{k}: optional; the menu's name for it, or unknown")
    for k, allowed in PROJECTOR_PICTURE_ENUMS.items():
        if k in ps and ps[k] not in allowed + (UNKNOWN,):
            errs.append(f"{where}.{k}: optional; one of {allowed + (UNKNOWN,)}")
    for group, keys in PROJECTOR_PICTURE_GROUPS.items():
        if group in ps:
            errs += _int_group_errors(f"{where}.{group}", ps[group], keys)
    if "color_management" in ps:
        cm = ps["color_management"]
        if cm != UNKNOWN and not (isinstance(cm, dict) and set(cm) == set(PRIMARIES)):
            errs.append(f"{where}.color_management: {{{', '.join(PRIMARIES)}}} or unknown")
        elif isinstance(cm, dict):
            for prim in PRIMARIES:
                errs += _int_group_errors(f"{where}.color_management.{prim}", cm[prim],
                                          {k: (0, None) for k in PRIMARY_KEYS})
    menu, eff = ps.get("position_menu"), ps.get("position_effective")
    if menu in POSITION_FLIP and eff != menu:
        errs.append(f"{where}.position_effective: must equal position_menu ({menu!r}) unless the menu is auto")
    if eff in POSITION_FLIP and p.get("projector_firmware_flip") != POSITION_FLIP[eff]:
        errs.append(f"{where}: position_effective {eff!r} means projector_firmware_flip {POSITION_FLIP[eff]!r}, "
                    f"not {p.get('projector_firmware_flip')!r}")
    return errs


def _int_group_errors(where: str, group: Any, keys: dict[str, tuple[int, int | None]]) -> list[str]:
    """A mapping with exactly `keys`, each an integer in its range or unknown; or the whole group unknown."""
    if group == UNKNOWN:
        return []
    if not (isinstance(group, dict) and set(group) == set(keys)):
        return [f"{where}: {{{', '.join(keys)}}} or unknown"]
    errs = []
    for k, (lo, hi) in keys.items():
        v = group[k]
        if not (v == UNKNOWN or (isinstance(v, int) and not isinstance(v, bool) and lo <= v
                                 and (hi is None or v <= hi))):
            errs.append(f"{where}.{k}: integer {lo}..{hi if hi is not None else ''} or unknown")
    return errs


def _projector_operation_errors(where: str, p: dict[str, Any]) -> list[str]:
    if "projector_operation" not in p:
        return []
    po, where = p["projector_operation"], f"{where}.projector_operation"
    if not isinstance(po, dict):
        return [f"{where}: a mapping"]
    known = set(PROJECTOR_OPERATION_ENUMS) | {"auto_power_off", "firmware"}
    extra = sorted(set(po) - known)
    errs = [f"{where}: unexpected keys {extra}"] if extra else []
    for k, allowed in PROJECTOR_OPERATION_ENUMS.items():
        if k in po and po[k] not in allowed + (UNKNOWN,):
            errs.append(f"{where}.{k}: one of {allowed + (UNKNOWN,)}")
    if "auto_power_off" in po and po["auto_power_off"] not in AUTO_POWER_OFF + (UNKNOWN,):
        errs.append(f"{where}.auto_power_off: one of {AUTO_POWER_OFF + (UNKNOWN,)}")
    if "firmware" in po:
        fw = po["firmware"]
        if not (isinstance(fw, dict) and set(fw) == set(FIRMWARE_KEYS)
                and all(isinstance(fw[k], str) and fw[k].strip() for k in FIRMWARE_KEYS)):
            errs.append(f"{where}.firmware: {{{', '.join(FIRMWARE_KEYS)}}} version strings (unknown allowed)")
    return errs


def _number_or_unknown(v: Any, minimum: float) -> bool:
    return v == UNKNOWN or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= minimum)


def _signed_or_unknown(v: Any) -> bool:
    """A finite number of either sign (a height below the reference face), or unknown."""
    return v == UNKNOWN or (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v))


def _layer_value_errors(where: str, values: dict[str, Any]) -> list[str]:
    errs = []
    if "part_id" in values and not (isinstance(values["part_id"], str) and
                                    re.match(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$", values["part_id"])):
        errs.append(f"{where}.part_id: a hardware_library part id (omit while there is none)")
    if "thickness_mm" in values and not _number_or_unknown(values["thickness_mm"], 0):
        errs.append(f"{where}.thickness_mm: number >= 0 or unknown")
    if "refractive_index" in values and not _number_or_unknown(values["refractive_index"], 1):
        errs.append(f"{where}.refractive_index: number >= 1 or unknown")
    return errs


def _xy_errors(where: str, v: Any) -> list[str]:
    if v == UNKNOWN:
        return []
    if not (isinstance(v, dict) and set(v) == {"x", "y"} and all(_number_or_unknown(v[a], 0) for a in "xy")):
        return [f"{where}: {{x, y}} numbers >= 0 (or unknown), or unknown"]
    return []


def _projection_nominal_errors(where: str, p: dict[str, Any]) -> list[str]:
    if "nominal_geometry" not in p:
        return []
    nominal, where = p["nominal_geometry"], f"{where}.nominal_geometry"
    if not isinstance(nominal, dict) or set(nominal) - set(PROJECTION_NOMINAL):
        return [f"{where}: only {PROJECTION_NOMINAL}"]
    errs = []
    for k in ("lens_nadir_canvas_px", "lens_nadir_uncertainty_px"):
        if k in nominal:
            errs += _xy_errors(f"{where}.{k}", nominal[k])
    if "lens_glass_to_film_mm" in nominal and not _number_or_unknown(nominal["lens_glass_to_film_mm"], 0):
        errs.append(f"{where}.lens_glass_to_film_mm: number >= 0 or unknown")
    return errs


def _display_mode_errors(where: str, p: dict[str, Any]) -> list[str]:
    if "display_mode" not in p:
        return []
    mode, where = p["display_mode"], f"{where}.display_mode"
    if not (isinstance(mode, dict) and set(mode) == set(DISPLAY_MODE_KEYS)):
        return [f"{where}: exactly {DISPLAY_MODE_KEYS}"]
    errs = []
    for k in ("width_px", "height_px"):
        v = mode[k]
        if not (v == UNKNOWN or (isinstance(v, int) and not isinstance(v, bool) and v > 0)):
            errs.append(f"{where}.{k}: integer > 0 or unknown")
    v = mode["refresh_rate_hz"]
    if not (v == UNKNOWN or (isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0)):
        errs.append(f"{where}.refresh_rate_hz: number > 0 or unknown")
    return errs


def _stimulus_render_rate_errors(where: str, p: dict[str, Any]) -> list[str]:
    """Frames per second the stimulus program renders; the display refresh must be a whole multiple of it."""
    if "stimulus_render_rate_hz" not in p:
        return []
    rate, where = p["stimulus_render_rate_hz"], f"{where}.stimulus_render_rate_hz"
    if rate == UNKNOWN:
        return []
    if not (isinstance(rate, int) and not isinstance(rate, bool) and rate > 0):
        return [f"{where}: integer > 0 or unknown"]
    refresh = p.get("display_mode", {}).get("refresh_rate_hz") if isinstance(p.get("display_mode"), dict) else None
    if not (isinstance(refresh, (int, float)) and not isinstance(refresh, bool) and refresh > 0):
        return [f"{where}: needs display_mode.refresh_rate_hz declared as a number"]
    k = round(refresh / rate)
    if k < 1 or abs(refresh - k * rate) > RENDER_RATE_TOLERANCE_HZ:
        return [f"{where}: display_mode.refresh_rate_hz {refresh} is not a whole multiple of {rate} "
                f"(within {RENDER_RATE_TOLERANCE_HZ} Hz)"]
    return []


def _room_orientation_errors(room: Any) -> list[str]:
    where = "room_orientation"
    if not isinstance(room, dict):
        return [f"{where}: not a mapping"]
    errs = [f"{where}: required keys {list(ROOM_KEYS)}, no others"] if set(room) != set(ROOM_KEYS) else []
    for k in ("canvas_minus_x", "canvas_minus_y"):
        if room.get(k) not in ROOM_DIRECTIONS + (UNKNOWN,):
            errs.append(f"{where}.{k}: one of {ROOM_DIRECTIONS + (UNKNOWN,)}")
    mx, my = room.get("canvas_minus_x"), room.get("canvas_minus_y")
    if mx in ROOM_AXES and my in ROOM_AXES and ROOM_AXES[mx] == ROOM_AXES[my]:
        errs.append(f"{where}: canvas_minus_x {mx!r} and canvas_minus_y {my!r} are the same room axis")
    if room.get("projector_offset_toward") not in CANVAS_DIRECTIONS + ("none", UNKNOWN):
        errs.append(f"{where}.projector_offset_toward: one of {CANVAS_DIRECTIONS + ('none', UNKNOWN)}")
    return errs + _evidence_errors(where, room.get("evidence"))


def _media_stack_errors(stack: Any) -> list[str]:
    where = "media_stack"
    if not isinstance(stack, dict):
        return [f"{where}: not a mapping"]
    errs = [f"{where}: unexpected keys {sorted(set(stack) - set(STACK_KEYS))}"] if set(stack) - set(STACK_KEYS) else []
    air = stack.get("air_between_film_and_fish")
    if not (isinstance(air, bool) or air == UNKNOWN):
        errs.append(f"{where}.air_between_film_and_fish: true, false or unknown")
    layers = stack.get("layers")
    if not isinstance(layers, list) or len(layers) < 2 or not all(isinstance(x, dict) for x in layers):
        return errs + [f"{where}.layers: a list of at least two layers, projector side first, the fish's water last"]
    ids = [layer.get("id") for layer in layers]
    for i, layer in enumerate(layers):
        lw = f"{where}.layers[{i}]"
        if not (isinstance(layer.get("id"), str) and LAYER_ID.match(layer["id"])):
            errs.append(f"{lw}.id: lowercase [a-z0-9_]+ required")
        extra = sorted(set(layer) - set(LAYER_KEYS))
        if extra:
            errs.append(f"{lw}: unexpected keys {extra}")
        if layer.get("medium") not in MEDIA + (UNKNOWN,):
            errs.append(f"{lw}.medium: one of {MEDIA + (UNKNOWN,)}")
        for k in ("thickness_mm", "refractive_index"):
            if k not in layer:
                errs.append(f"{lw}.{k}: required (unknown allowed)")
        errs += _layer_value_errors(lw, layer)
        if "evidence" in layer:
            errs += _evidence_errors(lw, layer["evidence"])
    if len(set(ids)) != len(ids):
        errs.append(f"{where}.layers: ids must be unique")
    films = [i for i, layer in enumerate(layers) if layer.get("medium") == "film"]
    if len(films) != 1 or films[0] == len(layers) - 1:
        errs.append(f"{where}.layers: exactly one film layer (the projected surface), not the last")
    elif air is False and any(layer.get("medium") == "air" for layer in layers[films[0] + 1:]):
        errs.append(f"{where}: air_between_film_and_fish is false but a layer after the film is air")
    arenas = stack.get("arenas")
    if not isinstance(arenas, dict) or not arenas:
        errs.append(f"{where}.arenas: at least one arena id (overrides may be empty)")
    else:
        for arena, overrides in arenas.items():
            aw = f"{where}.arenas.{arena}"
            if not isinstance(overrides, dict):
                errs.append(f"{aw}: a mapping of layer id -> overrides ({{}} for none)")
                continue
            for lid, values in overrides.items():
                if lid not in ids:
                    errs.append(f"{aw}.{lid}: not a layer id")
                elif not isinstance(values, dict) or set(values) - set(ARENA_OVERRIDES):
                    errs.append(f"{aw}.{lid}: only {ARENA_OVERRIDES}")
                else:
                    errs += _layer_value_errors(f"{aw}.{lid}", values)
    assumptions = stack.get("assumptions", {})
    if not isinstance(assumptions, dict) or set(assumptions) - set(STACK_ASSUMPTIONS):
        errs.append(f"{where}.assumptions: only {STACK_ASSUMPTIONS}")
    else:
        eye = assumptions.get("fish_eye_height_above_dish_floor_mm", UNKNOWN)
        if not _number_or_unknown(eye, 0):
            errs.append(f"{where}.assumptions.fish_eye_height_above_dish_floor_mm: number >= 0 or unknown")
        elif eye != UNKNOWN and not errs:
            for arena in arenas:
                depth = arena_layers(stack, arena)[-1].get("thickness_mm")
                if depth != UNKNOWN and eye > depth:
                    errs.append(f"{where}: {arena} eye height {eye} mm is above its water depth {depth} mm")
    if "support" in stack:
        errs += _support_errors(stack, arenas if isinstance(arenas, dict) else {}, errs == [])
    errs += _evidence_errors(where, stack.get("evidence"))
    return errs


def _imaging_errors(doc: dict[str, Any]) -> list[str]:
    where = "imaging_configurations"
    ic = doc["imaging_configurations"]
    if not isinstance(ic, dict):
        return [f"{where}: not a mapping"]
    stack = doc.get("media_stack")
    if not isinstance(stack, dict) or not isinstance(stack.get("layers"), list):
        return [f"{where}: needs media_stack (its layer and arena ids)"]
    if set(ic) != set(IMAGING_KEYS):
        return [f"{where}: required keys {list(IMAGING_KEYS)}, no others"]
    layers = [x for x in stack["layers"] if isinstance(x, dict)]
    ids = [x.get("id") for x in layers]
    film = next((i for i, x in enumerate(layers) if x.get("medium") == "film"), None)
    errs: list[str] = []

    ref = ic["reference_face"]
    rw = f"{where}.reference_face"
    if not isinstance(ref, dict) or set(ref) != set(REFERENCE_KEYS):
        errs.append(f"{rw}: required keys {list(REFERENCE_KEYS)}, no others")
        ref = {}
    else:
        if not (isinstance(ref["id"], str) and LAYER_ID.match(ref["id"])):
            errs.append(f"{rw}.id: lowercase [a-z0-9_]+ required")
        if ref["top_of_layer"] not in ids[:film]:
            errs.append(f"{rw}.top_of_layer: a media_stack layer id before the film ({ids[:film]})")
        if not _number_or_unknown(ref["refocus_tolerance_mm"], 0):
            errs.append(f"{rw}.refocus_tolerance_mm: number >= 0 or unknown")
        errs += _evidence_errors(rw, ref["evidence"])

    seats = ic["seats"]
    if not isinstance(seats, dict) or not seats:
        errs.append(f"{where}.seats: at least one seat")
        seats = {}
    for sid, seat in seats.items():
        sw = f"{where}.seats.{sid}"
        if not isinstance(seat, dict) or set(seat) != set(SEAT_KEYS):
            errs.append(f"{sw}: required keys {list(SEAT_KEYS)}, no others")
            continue
        if seat["seat_type"] not in SEAT_TYPES:
            errs.append(f"{sw}.seat_type: one of {SEAT_TYPES}")
        if not _signed_or_unknown(seat["height_above_reference_mm"]):
            errs.append(f"{sw}.height_above_reference_mm: a finite number (negative is below the reference) or unknown")
        for k in SEAT_PHYSICAL[2:]:
            if not _number_or_unknown(seat[k], 0):
                errs.append(f"{sw}.{k}: number >= 0 or unknown")
        errs += _evidence_errors(sw, seat["evidence"])

    configs = ic["configurations"]
    if not isinstance(configs, dict) or not configs:
        errs.append(f"{where}.configurations: at least one configuration")
        configs = {}
    for cid, c in configs.items():
        cw = f"{where}.configurations.{cid}"
        if not (isinstance(cid, str) and LAYER_ID.match(cid)):
            errs.append(f"{cw}: id must be lowercase [a-z0-9_]+")
        if not isinstance(c, dict) or set(c) != set(CONFIG_KEYS):
            errs.append(f"{cw}: required keys {list(CONFIG_KEYS)}, no others")
            continue
        seat = seats.get(c["seat"])
        if not isinstance(seat, dict):
            errs.append(f"{cw}.seat: one of {sorted(seats)}")
        sl = c["support_layers"]
        if not (isinstance(sl, list) and sl and all(isinstance(x, dict) and set(x) <= set(SUPPORT_LAYER_KEYS)
                                                    and "id" in x for x in sl)):
            errs.append(f"{cw}.support_layers: a non-empty list of {{id, part_id?}}")
        else:
            for i, x in enumerate(sl):
                if not (isinstance(x["id"], str) and LAYER_ID.match(x["id"])):
                    errs.append(f"{cw}.support_layers[{i}].id: lowercase [a-z0-9_]+ required")
                errs += _layer_value_errors(f"{cw}.support_layers[{i}]", x)
        under = c["under_screen_layers"]
        support_ids = [x.get("id") for x in sl] if isinstance(sl, list) and all(isinstance(x, dict) for x in sl) else []
        in_order = lambda pool: all(u in pool for u in under) and under == [i for i in pool if i in under]  # noqa: E731
        if not (isinstance(under, list) and (in_order(ids[:film]) or (c["layers_from"] is None and in_order(support_ids)))):
            errs.append(f"{cw}.under_screen_layers: media_stack layer ids before the film, in stack order; or, when "
                        f"layers_from is null, this configuration's support_layers ids, bottom first")
        if not (isinstance(c["dish_seat_types"], list) and c["dish_seat_types"]
                and all(t in SEAT_TYPES for t in c["dish_seat_types"])):
            errs.append(f"{cw}.dish_seat_types: a non-empty list from {SEAT_TYPES}")
        elif isinstance(seat, dict) and seat.get("seat_type") not in c["dish_seat_types"]:
            errs.append(f"{cw}.dish_seat_types: must include its seat's type {seat.get('seat_type')!r}")
        if not _number_or_unknown(c["placement_tolerance_mm"], 0):
            errs.append(f"{cw}.placement_tolerance_mm: number >= 0 or unknown")
        if c["z_eff_formula"] not in Z_EFF_FORMULAS:
            errs.append(f"{cw}.z_eff_formula: one of {Z_EFF_FORMULAS}")
        if c["layers_from"] not in LAYER_SOURCES:
            errs.append(f"{cw}.layers_from: media_stack or null")
        errs += _evidence_errors(cw, c["evidence"])
        errs += _screen_errors(cw, c, layers, ids, film, ref, seat)

    arenas = sorted(stack.get("arenas") or {})
    aa = ic["allowed_arena_assignments"]
    if not (isinstance(aa, list) and aa and all(isinstance(x, dict) for x in aa)):
        errs.append(f"{where}.allowed_arena_assignments: a non-empty list of arena -> configuration maps")
    else:
        for i, assign in enumerate(aa):
            aw = f"{where}.allowed_arena_assignments[{i}]"
            if sorted(assign) != arenas:
                errs.append(f"{aw}: must name every media_stack arena {arenas}")
            bad = sorted({v for v in assign.values() if v not in configs}, key=str)
            if bad:
                errs.append(f"{aw}: unknown configurations {bad}")
        if len({json.dumps(x, sort_keys=True) for x in aa}) != len(aa):
            errs.append(f"{where}.allowed_arena_assignments: duplicate entries")
    return errs + _evidence_errors(where, ic["evidence"])


def _screen_errors(cw: str, c: dict[str, Any], layers: list[dict[str, Any]], ids: list[Any], film: int | None,
                   ref: dict[str, Any], seat: Any) -> list[str]:
    sc = c["screen"]
    sw = f"{cw}.screen"
    insert = isinstance(sc, dict) and sc.get("carried_by") == "dish_insert"
    keys = SCREEN_INSERT_KEYS if insert else SCREEN_KEYS
    if not isinstance(sc, dict) or set(sc) != set(keys):
        return [f"{sw}: required keys {list(keys)}, no others"]
    errs = []
    h = sc["height_above_reference_mm"]
    if insert:
        # Derived per arena by the consumer: seat height + the dish part's base_thickness + the insert part's
        # thickness. One number cannot hold it (dishes differ), so the rig file states none.
        if h is not None:
            errs.append(f"{sw}.height_above_reference_mm: null when a dish insert carries the screen (derived per arena)")
        if sc["layer_id"] is not None:
            errs.append(f"{sw}.layer_id: null when a dish insert carries the screen")
        if c["layers_from"] is not None:
            errs.append(f"{cw}.layers_from: null when a dish insert carries the screen")
        if not (isinstance(sc["part_id"], str) and PART_ID.match(sc["part_id"])):
            errs.append(f"{sw}.part_id: the hardware_library part id of the insert")
        return errs
    if sc["carried_by"] == "dish":
        # A dish-carried screen may sit below the reference face (rev 19: a frosted underside on a seat
        # below it); the seat check below still keeps it at or above a flat_rest seat.
        if not _signed_or_unknown(h):
            errs.append(f"{sw}.height_above_reference_mm: a number or unknown")
    elif not _number_or_unknown(h, 0):
        errs.append(f"{sw}.height_above_reference_mm: number >= 0 or unknown")
    if sc["carried_by"] == "rig_layer":
        if film is None or sc["layer_id"] != ids[film]:
            errs.append(f"{sw}.layer_id: the media_stack film layer when carried_by is rig_layer")
        if c["layers_from"] != "media_stack":
            errs.append(f"{cw}.layers_from: media_stack when the screen is a rig layer")
        top = ref.get("top_of_layer")
        if not errs and top in ids and _number_or_unknown(h, 0) and h != UNKNOWN:
            # The screen's fish-side face: every layer above the reference face, up to and including the film.
            t = [x["thickness_mm"] for x in layers[ids.index(top) + 1:film + 1]]
            if UNKNOWN not in t and abs(sum(t) - h) > SUM_TOLERANCE_MM:
                errs.append(f"{sw}.height_above_reference_mm: {h}, but the media_stack layers from "
                            f"{top} up to the film's top sum to {round(sum(t), 3)}")
    elif sc["carried_by"] == "dish":
        if sc["layer_id"] is not None:
            errs.append(f"{sw}.layer_id: null when the dish carries the screen")
        if c["layers_from"] is not None:
            errs.append(f"{cw}.layers_from: null when the dish carries the screen")
        # A nominal: the dish's own screen height (seat height + its screen face's offset, from the part)
        # must be within reference_face.refocus_tolerance_mm of it, which the consumer checks per dish.
        seat_h = seat.get("height_above_reference_mm") if isinstance(seat, dict) else UNKNOWN
        if (isinstance(seat, dict) and seat.get("seat_type") == "flat_rest" and _signed_or_unknown(h)
                and _signed_or_unknown(seat_h) and UNKNOWN not in (h, seat_h) and h < seat_h - SUM_TOLERANCE_MM):
            errs.append(f"{sw}.height_above_reference_mm: {h} is below its seat height {seat_h}; a dish resting "
                        f"flat carries its screen at or above the seat")
    else:
        errs.append(f"{sw}.carried_by: one of {SCREEN_CARRIERS}")
    return errs


def _support_errors(stack: dict[str, Any], arenas: dict[str, Any], structure_ok: bool) -> list[str]:
    where = "media_stack.support"
    sup = stack["support"]
    if not isinstance(sup, dict):
        return [f"{where}: a mapping"]
    errs = [f"{where}: unexpected keys {sorted(set(sup) - set(SUPPORT_KEYS))}"] if set(sup) - set(SUPPORT_KEYS) else []
    errs += [f"{where}.{k}: required" for k in ("fill_layer", "evidence") if k not in sup]
    if not any(k in sup for k in SUPPORT_HEIGHTS):
        errs.append(f"{where}: one of {', '.join(SUPPORT_HEIGHTS)} is required")
    for k in SUPPORT_HEIGHTS:
        if k in sup and not _number_or_unknown(sup[k], 0):
            errs.append(f"{where}.{k}: number >= 0 or unknown")
    datum = sup.get("dish_floor_above_film_mm", UNKNOWN)
    if "evidence" in sup:
        errs += _evidence_errors(where, sup["evidence"])
    if errs or not structure_ok:
        return errs
    between_ids = [layer["id"] for layer in _between(stack["layers"])]
    if sup["fill_layer"] not in between_ids:
        return [f"{where}.fill_layer: a layer id between the film and the fish's water ({between_ids})"]
    if datum == UNKNOWN:
        return errs
    for arena in arenas:
        between = _between(arena_layers(stack, arena))
        others = [layer["thickness_mm"] for layer in between if layer["id"] != sup["fill_layer"]]
        if UNKNOWN in others:
            continue
        if sum(others) > datum + SUM_TOLERANCE_MM:
            errs.append(f"{where}: {arena} layers between the film and {sup['fill_layer']} are {round(sum(others), 3)} mm, "
                        f"more than dish_floor_above_film_mm {datum}")
        thicknesses = [layer["thickness_mm"] for layer in between]
        if UNKNOWN not in thicknesses and abs(sum(thicknesses) - datum) > SUM_TOLERANCE_MM:
            errs.append(f"{where}: {arena} layers between the film and the fish's water sum to "
                        f"{round(sum(thicknesses), 3)} mm, but dish_floor_above_film_mm is {datum}")
    return errs


def validate(doc: Any) -> list[str]:
    """Structural checks plus: stored derived values equal the computed ones."""
    if not isinstance(doc, dict):
        return ["document is not a mapping"]
    errs: list[str] = []
    if doc.get("schema") != {"name": "rig_config", "version": 1}:
        errs.append("schema: must be {name: rig_config, version: 1}")
    if not (isinstance(doc.get("rig_id"), str) and re.match(r"^[a-z0-9_]+$", doc["rig_id"])):
        errs.append("rig_id: lowercase [a-z0-9_]+ required")
    rev = doc.get("rig_geometry_revision")
    if not (isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1):
        errs.append("rig_geometry_revision: integer >= 1 required")
    if not doc.get("description"):
        errs.append("description: required")
    lpc = doc.get("last_physical_change")
    if not (lpc == UNKNOWN or (isinstance(lpc, str) and DATE.match(lpc))):
        errs.append("last_physical_change: quoted YYYY-MM-DD or unknown")
    prov = doc.get("provenance")
    if not isinstance(prov, dict) or not prov.get("declared_by") or not DATE.match(str(prov.get("declared_at", ""))):
        errs.append("provenance: declared_by and quoted declared_at (YYYY-MM-DD) required")

    paths = doc.get("projection_paths")
    if not isinstance(paths, dict) or not paths:
        return errs + ["projection_paths: at least one required"]
    for pid, p in paths.items():
        where = f"projection_paths.{pid}"
        if not isinstance(p, dict):
            errs.append(f"{where}: not a mapping")
            continue
        for k, allowed in PROJECTION_ENUMS.items():
            if p.get(k) not in allowed + (UNKNOWN,):
                errs.append(f"{where}.{k}: one of {allowed + (UNKNOWN,)}")
        if p.get("projector_mount_rotation_deg_about_optical_axis") not in ROTATIONS + (UNKNOWN,):
            errs.append(f"{where}.projector_mount_rotation_deg_about_optical_axis: one of {ROTATIONS} or unknown")
        if not _count_ok(p.get("optical_mirror_count")):
            errs.append(f"{where}.optical_mirror_count: integer >= 0 or unknown")
        errs += _projector_settings_errors(where, p)
        errs += _projector_operation_errors(where, p)
        errs += _projection_nominal_errors(where, p)
        errs += _display_mode_errors(where, p)
        errs += _stimulus_render_rate_errors(where, p)
        errs += _evidence_errors(where, p.get("evidence"))

    cams = doc.get("cameras")
    if not isinstance(cams, dict) or not cams:
        return errs + ["cameras: at least one required"]
    for serial, c in cams.items():
        where = f"cameras.{serial}"
        if not (isinstance(serial, str) and serial.isdigit()):
            errs.append(f"{where}: key must be the camera serial_number as a quoted string")
        if not isinstance(c, dict):
            errs.append(f"{where}: not a mapping")
            continue
        for k, allowed in CAMERA_ENUMS.items():
            if c.get(k) not in allowed + (UNKNOWN,):
                errs.append(f"{where}.{k}: one of {allowed + (UNKNOWN,)}")
        if not _count_ok(c.get("optical_mirror_count")):
            errs.append(f"{where}.optical_mirror_count: integer >= 0 or unknown")
        for k in ("reverse_x", "reverse_y"):
            if not (isinstance(c.get(k), bool) or c.get(k) in (UNKNOWN, NOT_SUPPORTED)):
                errs.append(f"{where}.{k}: true, false, {NOT_SUPPORTED} or unknown")
        if isinstance(c.get("rotation_deg"), bool) or c.get("rotation_deg") not in ROTATIONS + (UNKNOWN,):
            errs.append(f"{where}.rotation_deg: one of {ROTATIONS} or unknown")
        nominal = c.get("nominal_geometry", {})
        if not isinstance(nominal, dict) or set(nominal) - set(CAMERA_NOMINAL):
            errs.append(f"{where}.nominal_geometry: only {CAMERA_NOMINAL}")
        else:
            for k, v in nominal.items():
                if not (v == UNKNOWN or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0)):
                    errs.append(f"{where}.nominal_geometry.{k}: number >= 0 or unknown")
        errs += _evidence_errors(where, c.get("evidence"))
    if "media_stack" in doc:
        errs += _media_stack_errors(doc["media_stack"])
    if "room_orientation" in doc:
        errs += _room_orientation_errors(doc["room_orientation"])
    if "imaging_configurations" in doc:
        errs += _imaging_errors(doc)
    if errs:
        return errs

    want = derived(doc)
    for pid, p in paths.items():
        got = (p.get("derived") or {}).get("canvas_space_parity")
        if got != want["projection_paths"][pid]["canvas_space_parity"]:
            errs.append(f"projection_paths.{pid}.derived.canvas_space_parity: {got!r}, computed "
                        f"{want['projection_paths'][pid]['canvas_space_parity']!r}")
    for serial, c in cams.items():
        for k, v in want["cameras"][serial].items():
            got = (c.get("derived") or {}).get(k)
            if got != v:
                errs.append(f"cameras.{serial}.derived.{k}: {got!r}, computed {v!r}")
    if "media_stack" in doc:
        got = doc["media_stack"].get("derived")
        if got != want["media_stack"]:
            errs.append(f"media_stack.derived: {got!r}, computed {want['media_stack']!r}")
    return errs


def validate_binding(host: str, host_cfg: dict[str, Any], rig_docs: dict[str, dict[str, Any]]) -> list[str]:
    """hosts/<host>/config.yml `rigs:` block against the rig documents it names."""
    errs = []
    serials = {str(c.get("serial_number")) for c in (host_cfg.get("cameras") or {}).values()}
    outputs_seen: set[str] = set()
    for i, b in enumerate(host_cfg.get("rigs") or []):
        rid = b.get("rig_id")
        doc = rig_docs.get(rid)
        if doc is None:
            errs.append(f"{host}: rigs[{i}].rig_id {rid!r} has no rigs/{rid}/rig.yml")
            continue
        for s in doc["cameras"]:
            if s not in serials:
                errs.append(f"{host}: rig {rid} camera {s} is not in this host's cameras")
        used = set()
        for o in b.get("display_outputs") or []:
            name, pid = o.get("output_name"), o.get("projection_path")
            if not name:
                errs.append(f"{host}: rig {rid} display output without output_name")
            elif name in outputs_seen:
                errs.append(f"{host}: display output {name} bound twice")
            outputs_seen.add(name)
            if pid not in doc["projection_paths"]:
                errs.append(f"{host}: rig {rid} output {name} names unknown projection_path {pid!r}")
            screen = o.get("x_screen", 0)
            if not (isinstance(screen, int) and not isinstance(screen, bool) and screen >= 0):
                errs.append(f"{host}: rig {rid} output {name} x_screen must be an integer >= 0")
            used.add(pid)
        missing = sorted(set(doc["projection_paths"]) - used)
        if missing:
            errs.append(f"{host}: rig {rid} projection_paths not driven by any output: {missing}")
    return errs


def location_errors(path: Path, doc: dict[str, Any]) -> list[str]:
    """A rig document's rig_id must name the directory it lives in (rigs/<rig_id>/rig.yml)."""
    path = Path(path)
    if path.name == "rig.yml" and isinstance(doc, dict) and doc.get("rig_id") != path.parent.name:
        return [f"rig_id {doc.get('rig_id')!r} does not match its directory rigs/{path.parent.name}/"]
    return []


def load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text())


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[3], file=sys.stderr)
        return 2
    doc = load(Path(argv[0]))
    errs = validate(doc) + location_errors(Path(argv[0]), doc)
    for e in errs:
        print(f"  {e}", file=sys.stderr)
    if isinstance(doc, dict) and "projection_paths" in doc and "cameras" in doc:
        try:
            print(json.dumps(derived(doc), indent=2))
            print(f"physical_sha256: {physical_digest(doc)}")
            print(f"orientation_sha256: {orientation_digest(doc)}")
        except (KeyError, TypeError) as e:
            print(f"cannot derive: {e!r}", file=sys.stderr)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

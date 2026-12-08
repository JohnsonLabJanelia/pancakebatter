# rigs/

> **Draft** (branch `draft/rig-config-v1`, 2026-10-12) for Palette PR jmdelahanty/palette#377.
> Nothing here is installed yet; the installer section below is the proposal.

One directory per rig, named by `rig_id`:

```
rigs/<rig_id>/
  rig.yml           # rig_config v1: declared physical/optical layout
  revisions.json    # physical digest of every rig_geometry_revision
```

A rig is not a host. One host may drive several rigs and a rig may move hosts, so the
rig document holds only what is physically built, and `hosts/<host>/config.yml` holds a
`rigs:` binding: which rig ids that host drives, which display output drives each
projection path, and the projector hardware on that output. An output on a second X screen
says so with `x_screen` (the screen number of `$DISPLAY`, e.g. 1 for `:1.1`; absent = the
default screen), which Citrus uses to open its stimulus window there.

## Who owns what

| Fact | Owner | Where |
|---|---|---|
| Camera hardware (model, serial, sensor, lens, NIC, IP, transceiver) | pancakebatter | `hosts/<host>/config.yml` `cameras:` |
| Projector hardware, display output → projection path | pancakebatter | `hosts/<host>/config.yml` `rigs:` |
| Projection geometry, camera mount side, mirrors, expected flips/rotation | pancakebatter | `rigs/<rig_id>/rig.yml` |
| Applied camera state per recording (AOI, binning, readbacks) | Orange | start snapshot `camera_geometry_v1` |
| Session display state (xrandr verbose, presentation mapping) | Citrus | session metadata |
| Camera → arena(s), homographies, scale, commissioning | Citrus | registered geometry / calibration |

`serial_number` is the only join between a rig document and host inventory. Camera → arena
is deliberately absent: a camera can observe several sub-arenas or an arena group, and that
is Citrus's per-canvas registered geometry. The camera fields here are **expectations**:
Orange's per-recording readback is checked against them, they are not the applied values.

## Values

Every physical field is a declared value or the string `unknown`. A consumer treats
`unknown` as undeclared, never as a default. Missing and `null` are invalid, so absence
cannot be mistaken for either.

`reverse_x` / `reverse_y` also take `not_supported_by_firmware`: the camera has no
ReverseX/ReverseY node (true of the HB-20000-SB; its GenICam XML has neither), so it cannot
flip. This is distinct from `false` (a supported setting expected off) and from `unknown`.

`camera.nominal_geometry` (`height_above_gel_mm`, `optical_axis_tilt_from_nadir_deg`) is
optional and consumed by no runtime today; it exists for the deferred parallax model. Scale
stays in Citrus calibration.

## Parity rules

Reference view: **the dish seen from above**, image +x right, +y down. Each reflection is a
factor −1; rotations are +1. A product with any `unknown` factor is `unknown`.
`rigconfig.py` is the only implementation; the stored `derived` values must equal it
(tests enforce this), so consumers read them instead of recomputing.

**`projection_paths.<id>.derived.canvas_space_parity`** =
`projection_mode` × `projector_firmware_flip` × (−1)^`optical_mirror_count`

| Field | +1 | −1 |
|---|---|---|
| `projection_mode` (physical, relative to the reference view) | `front`: light reaches the image surface from above | `rear`: light arrives from below, image seen through the surface |
| `projector_firmware_flip` (net menu mirroring) | `none`, `both` (= 180° rotation) | `horizontal`, `vertical` |
| `optical_mirror_count` (projector lens → image surface) | even | odd |
| `projector_mount`, `projector_mount_rotation_deg_about_optical_axis` | always (rotations) | — |

`projection_mode` is the physical geometry, **not** the projector menu. The menu goes in
`projector_firmware_flip`, with the menu state itself in `projector_settings` (below).

### BenQ X3100i Projector Position

Source: BenQ X3100i user manual v1.00 (2023-09), Installation menu pp. 45-46, RS-232 table
pp. 60-64 ([PDF](https://esupportdownload.benq.com/esupport/PROJECTOR/UserManual/X3100i/X3100i_UM_EN_230919170246.pdf),
sha256 `fa90efe9659d26ae8da8bca0cc68bf0e8fe70de81a3057a8f85b563e5579563f`; a local copy is in
`~/Documents/vendor_manuals/benq_x3100i/` on pancake0, not in this repo: vendor copyright).

| Menu (Installation > Projector Position) | RS-232 name (`*pp=` code) | `position_menu` / `position_effective` | `projector_firmware_flip` |
|---|---|---|---|
| Front | Front Table (`FT`) | `front` | `none` |
| Rear | Rear Table (`RE`) | `rear` | `horizontal` |
| Front Ceiling | Front Ceiling (`FC`) | `front_ceiling` | `both` |
| Rear Ceiling | Rear Ceiling (`RC`) | `rear_ceiling` | `vertical` |
| Auto | (no write command) | `auto` / the mode it chose | from the effective mode |

- **Auto.** The manual says the projector picks a position by itself at power-on. With Auto in
  the menu, the menu does not say which flip is applied; `position_effective` must come from
  RS-232 `*pp=?#` or a test pattern. On omnifin0 the body is upside down and points up, so do
  not guess what Auto picks.
- **The flip column is BenQ convention, not stated in the manual.** The manual says where each
  position is used, never which mirroring it applies. Confirm by projecting an asymmetric
  pattern (an "F") and photographing it from above.
- `rigconfig.validate` refuses a `projector_firmware_flip` that disagrees with a declared
  `position_effective`, and a `position_effective` that differs from a non-Auto `position_menu`.

### Projector settings

`projection_paths.<id>.projector_settings` records menu state that changes where or how the canvas
lands. Every key is required (`unknown` allowed) and is part of the physical digest, so changing
one needs a revision bump. Vocabulary is the BenQ X3100i menu; another projector model would add
its own values.

| Key | Values | Menu | RS-232 read |
|---|---|---|---|
| `position_menu` | auto, front, front_ceiling, rear, rear_ceiling | Installation > Projector Position | — (reads the effective one) |
| `position_effective` | front, front_ceiling, rear, rear_ceiling | — | `*pp=?#` |
| `keystone_h`, `keystone_v` | −30 to 30 (want 0: non-zero warps the canvas) | Installation > 2D Keystone | `*hkeystone=?#`, `*vkeystone=?#` |
| `digital_zoom_percent` | 80 to 100 (100 = off) | Game Settings > Digital Zoom | none |
| `aspect_ratio` | auto, 4:3, 16:9 | Display > Aspect Ratio | `*asp=?#` |
| `upscaling_4k` | on, off | Display > 4K Upscaling | none |

**Picture settings (optional).** `brightness` and `contrast` (0 to 100) and `sharpness` (integer
≥ 0; the manual states no range) are the Picture menu values. They change how bright the canvas
is, not where it lands, so they are optional: a rig that omits them keeps its digest. Once present
they are physical, so a menu change is a revision bump. The SpecSail record of the change
(time window, evidence) goes in the rig's events ledger; rig.yml holds the current value.
`input_source` (e.g. HDMI-1; RS-232 `*sour=?#` answers HDMI for HDMI-1) and `picture_mode` (e.g. User;
`*appmod=?#` answers USER1) are optional menu names, physical when present. They matter because the
X3100i keeps a picture mode per input: moving the cable to another input changes the picture
settings in effect without anyone touching the Picture menu (omnifin0 events e4/e5, 2026-11-10).

**Colour and light settings (optional, rev 13 on omnifin0).** These set the canvas's colour and level
response. Like the picture settings, they are physical once present, but outside the orientation digest.

| Key | Values | Menu (Picture > Advanced Color Settings unless noted) | RS-232 read |
|---|---|---|---|
| `gamma` | "1.8" to "2.6", benq, native | Gamma Selection | `*gamma=?#` |
| `color_temperature` | normal, cool, warm, native | Color Temperature | `*ct=?#` |
| `color_temperature_tuning` | `{r_gain, g_gain, b_gain}` 0-200, `{r_offset, g_offset, b_offset}` 0-511 (neutral 100, 256) | Color Temperature Tuning | `*RGain=?#` ... `*BOffset=?#` |
| `color_management` | per primary (red, green, blue, cyan, magenta, yellow): `{hue, saturation, gain}` | Color Management | only the selected primary: `*primcr=?#`, `*hue=?#`, `*saturation=?#`, `*gain=?#` |
| `white_balance` | `{r_gain, g_gain, b_gain}` | Color Management > White Balance | `*WRGain=?#` ... |
| `light_source_mode` | normal, eco, dynamic | Light Source Mode | `*lampm=?#` (LNOR = normal) |
| `hdmi_signal_format` | auto, limited, full | Display > HDMI Settings > Signal Format | none |
| `hdr_brightness` | -2 to 2 | HDR Brightness (rev 15) | `*hdrbri=?#` answers "Block item" with SDR input |
| `noise_reduction` | 0-15 | Noise Reduction (rev 15) | none |
| `details_adjustment` | off, low, high | Game & Pic > Details Adjustment (rev 15) | none |
| `auto_game_mode` | on, off | Game & Pic > Auto Game Mode (rev 15); on can switch the picture mode on a game signal | none |
| `test_pattern` | on, off | Installation > Test Pattern (rev 15); on replaces the canvas | none |

**`projection_paths.<id>.projector_operation` (optional, not physical).** These settings change how the
projector powers on, which input it shows or how it identifies itself, but not the light on the canvas.
They are outside the physical digest, so a change needs no revision, but goes in the events ledger.

| Key | Values | Menu | RS-232 read | Why it matters |
|---|---|---|---|---|
| `qs02_media_streaming` | on, off | System > Operation Settings > BenQ HDMI Media Streaming (QS02) | none | On: a "dongle not detected" notice at every power-on that waits for OK |
| `quick_auto_search` | on, off | Display > Auto Source Search | `*QAS=?#` | On: the projector may switch inputs if its input loses signal |
| `direct_power_on` | on, off | System > Operation Settings > Power On/Off | `*directpower=?#` | On: powers up as soon as mains power arrives |
| `auto_power_off` | disable, 3/10/15/20/25/30 (minutes) | same | none | Turns the projector off after that long without signal |
| `high_altitude` | on, off | System > High Altitude Mode | `*Highaltitude=?#` | Fan speed |
| `hdmi_edid` | enhanced, standard | Display > HDMI Settings > EDID | none | Standard caps the input at 1080p60 and changes the EDID the host saved ([`docs/display_and_projector_edid.md`](../docs/display_and_projector_edid.md)) |
| `hdmi_equalizer` | auto, 1-5 | Display > HDMI Settings > Equalizer, for the input in use (rev 15) | none | keeps the HDMI signal clean over long cables; not the light on the canvas |
| `firmware` | `{system, scaler, mcu}` strings | — | `*sysfwversion=?#`, `*scalerfwversion=?#`, `*mcufwversion=?#` | A firmware update can change any of the above |

**Checking the projector against rig.yml.** Read-only RS-232 reads (`=?#` only) cover most keys. For
the rest (`upscaling_4k`, `digital_zoom_percent`, `hdmi_signal_format`, `qs02_media_streaming`,
`auto_power_off`, `hdmi_edid`, and the non-selected primaries), look in the menu.

**`projection_paths.<id>.display_mode` (optional)** `{width_px, height_px, refresh_rate_hz}` is the
video mode the host drives this path at; canvas pixels (lens nadir, homographies) are in its width
and height. Physical when present (a refresh change invalidates photometry), not part of the
orientation digest. Citrus reads it with the host binding's `output_name` and refuses START when
the live mode on that output differs. On pancake0 the mode comes from the X configuration (screen 1's
`metamodes`, with the projector's saved EDID; [`docs/display_and_projector_edid.md`](../docs/display_and_projector_edid.md)),
so a cable swap that renames the connector needs that file changed.

**`projection_paths.<id>.stimulus_render_rate_hz` (optional)** is how many frames per second the
stimulus program (Citrus) renders on this path: a positive integer or `unknown`. Display refresh
(how often the projector redraws) and render rate (how often a new frame is submitted) are
separate facts; when it is an integer, `display_mode.refresh_rate_hz` must be a number within
0.05 Hz of a whole multiple of it (240/120 and 240/240 pass, 119.88/120 is refused). Physical when
present, not part of the orientation digest. Citrus refuses to open its stimulus window when it is
missing or `unknown`; there is no default.

**`projection_paths.<id>.nominal_geometry` (optional)** mirrors the cameras' block: consumed by no
runtime today, physical when present. `lens_nadir_canvas_px` `{x, y}` is the canvas pixel
straight above the lens front glass, **not** where the optical axis lands and not a principal
point; `lens_nadir_uncertainty_px` `{x, y}` is its uncertainty; `lens_glass_to_film_mm` is the
vertical distance from the lens front glass to the film.

The projector's serial number and firmware are instance facts and go in the host binding
(`projector.serial_number`, `projector.firmware_version`): menu Information > Service Code and
Firmware Version, or RS-232 `*serialnumber=?#` and `*sysfwversion=?#` (also `*scalerfwversion=?#`,
`*mcufwversion=?#`, `*modelname=?#`).

**RS-232 readback (not set up).** The X3100i has a 9-pin RS-232 port (pin 2 RX, 3 TX, 5 GND;
baud rate 9600-115200, set in Installation > Baud Rate). Commands are ASCII `<CR>*cmd=?#<CR>`.
pancake0 has no serial adapter today. With a USB-RS-232 cable, a read-only script could capture
the keys above (except digital zoom and 4K upscaling) at install time or per session, instead of
someone reading the menu. The manual does not show the reply format; check it on the device first.

The product relates `citrus.display_canvas_px`, as scanned out with an **unreflected xrandr
output**, to the canvas as it lands on the dish seen from above. It does **not** include:

- **Citrus's OpenGL presentation reflection.** It reaches the scanned-out raster (Citrus
  verified 2026-10-12: the fullscreen quad maps texcoord v=0 to the window bottom and the
  canvas is uploaded row 0 first; the H5 presentation mapping declares the framebuffer as
  the top-left view of the raster delivered to the output, y' = H − y). It is a Citrus
  software fact, so Citrus composes it per session; it does not belong in the rig document.
- **The session's xrandr rotation/reflection/transform.** Citrus captures it per session
  (§4 of the contract). Session canvas parity = `canvas_space_parity` × xrandr reflection
  parity (`X` or `Y` = −1, both = +1, rotations +1).

So a consumer checking a camera.recorded_px → citrus.display_canvas_px homography requires

```
sign(det H) = recorded_space_parity × canvas_space_parity × (−1, GL presentation flip) × xrandr reflection parity
```

**`cameras.<serial>.derived.recorded_space_parity`** =
`viewing_side` × (−1)^`optical_mirror_count` × `reverse_x` × `reverse_y`

| Field | +1 | −1 |
|---|---|---|
| `viewing_side`: side of the dish the optical path leaves toward the camera, before any fold mirror | `dorsal` | `ventral` |
| `optical_mirror_count` (dish → camera) | even | odd |
| `reverse_x`, `reverse_y` | `false`, `not_supported_by_firmware` | `true` |
| `rotation_deg` | always (rotation) | — |

**`cameras.<serial>.derived.expected_camera_to_canvas_handedness.<path>`** = `preserved` when
`recorded_space_parity` × that path's `canvas_space_parity` = +1, `reflected` when −1.
Definition (agreed with Citrus, 2026-10-27): the sign of det of the Jacobian of camera.recorded_px →
stimulus output raster px (the scanned-out raster of an unreflected xrandr output), at the arena
centre; both rasters top-left origin, +x right, +y down; +1 preserved, −1 reflected. It excludes
Citrus's presentation reflection between its composition canvas and that raster, and any xrandr
reflection; Citrus composes both per session. Citrus's promotion check expects sign det(camera_native_px
→ final_display_canvas_px) = this × presentation parity (from the session's /presentation_mapping) ×
xrandr reflection parity × Orange's raster factor (+1: Orange saves the sensor raster unflipped), and
refuses on a mismatch or an `unknown`. It is
keyed by projection path, not arena, and assumes an unreflected xrandr output; Citrus composes
the session's xrandr reflection before comparing with a homography's determinant sign.

## Media stack

`media_stack` (optional) lists the layers light crosses on its way from the projector to the fish.
The eye-to-film distance comes from it, and that distance sets stimulus visual angles. Stack facts
describe the assembled rig, so they live here, not in a hardware_library part record.

```yaml
media_stack:
  air_between_film_and_fish: false      # true / false / unknown; false is checked against the layers
  layers:                               # projector side first; the last layer is the fish's water
    - {id: shelf, medium: acrylic, thickness_mm: unknown, refractive_index: unknown}
    - {id: water_under_film, medium: water, thickness_mm: unknown, refractive_index: 1.333,
       refractive_index_source: "..."}  # free text, not in the digest
    - {id: film, medium: film, part_id: optic.fish_imaging.arena_diffuser_disc, thickness_mm: unknown,
       refractive_index: unknown}
    - ...
    - {id: dish_water, medium: water, thickness_mm: unknown, refractive_index: 1.333}   # nominal depth
  arenas:                               # arena id -> {layer id -> overrides}; {} uses the shared stack
    arena_3: {dish_base: {thickness_mm: unknown}}
  assumptions:
    fish_eye_height_above_dish_floor_mm: unknown   # assumed, not built
  support:                              # optional: the dish hangs from a fixed datum
    holder_top_above_film_mm: unknown   # the datum the dish hangs from, above the film's fish-side face
    fill_layer: water_film_to_dish      # the layer that takes up what the dish base leaves
    evidence: {note, declared_by, declared_at}
  evidence: {note, declared_by, declared_at}       # layers may carry their own evidence too
  derived:                              # per arena, computed by rigconfig.py
    arena_3: {eye_to_film_mm: unknown, eye_to_film_paraxial_mm: unknown}
```

- `medium` is one of `air`, `water`, `acrylic`, `polystyrene`, `glass`, `film`, `other`, `unknown`.
  The stack has exactly one `film` layer (the projected surface), and it is not the last layer.
- `air_between_film_and_fish: false` means no layer after the film is `air`. Air before the film
  (projector side) is allowed; it can be omitted, since it changes neither where the image forms
  nor the eye-to-film distance.
- Arena overrides take `part_id`, `thickness_mm` and `refractive_index`, for things that differ
  per arena, such as the dish base.
- The last layer's `thickness_mm` is the nominal water depth. The per-recording fill volume goes
  in session metadata. An assumed eye height above that water's floor must not exceed the depth.
- `eye_to_film_mm` = the thicknesses of the layers strictly between the film and the fish's water,
  plus the assumed eye height. It is measured from the film's fish-side face, so the film's own
  thickness is not counted.
- `eye_to_film_paraxial_mm` = n_eye × Σ tᵢ/nᵢ over the same layers, with the eye height counted
  in the eye's own medium. For flat parallel layers and small angles, a film feature at lateral
  offset x subtends x / that distance at the eye. A product with any `unknown` is `unknown`, as
  with parities. The values are stored, and tests check them against `rigconfig.py`.

- `support` (optional) is for a dish that does not rest on the layers below it but hangs from a
  fixed datum, such as winglets on the holder rim. It needs one of two heights above the film's
  fish-side face:
  - `holder_top_above_film_mm` is the datum's height. This is the rig fact to declare when dishes
    differ. The dish floor is then this minus the dish's own seat-to-floor drop, which the consumer
    derives per arena from the dish in it (Citrus logs it as `dish_floor_above_image_plane_mm`). On
    its own it gives no `eye_to_film_mm` and fills no layer.
  - `dish_floor_above_film_mm` is **legacy** (omnifin0 revision 14 only; Jeremy, 2026-11-14). It is
    still accepted, so v1 documents stay valid, but new revisions declare `holder_top_above_film_mm`
    instead. It meant the fish water's floor height; with it, whatever the dish base,
  `eye_to_film_mm` = that height + the assumed eye height, with no dish base needed. `fill_layer`
  names the layer between the film and the fish's water whose thickness is what is left over, usually
  the water under the dish. It may stay `unknown`: when every other layer between the film and the
  fish's water is known for an arena, `rigconfig.py` fills it in for the paraxial value. When all of
  them are declared, they must add up to `dish_floor_above_film_mm`, and `rigconfig.py` checks this.

- **Rig, dish and session.** When dishes are swapped between recordings, rig.yml holds only what
  is at or below the image plane (shelf, film, holder) and the `support` height. The layers above the
  film stay in the list as slots, which keeps the order and the no-air flag, but their thicknesses are
  `unknown`. The dish's base and index come from the dish's own record (a hardware_library tank
  part). Which dish is in which arena, the fill and the eye height come from the session. Arenas are
  then `{}`, `assumptions` is left out, and `derived` is `unknown`. The consumer, for example Citrus at
  START, computes eye-to-film from `support.holder_top_above_film_mm`, the dish's seat-to-floor drop
  and the session's eye height. omnifin0 works this way from revision 14 (revision 15 for
  `holder_top_above_film_mm`; revision 14 declared the same 8.13 as `dish_floor_above_film_mm`).

Layers, arena overrides, assumptions, `support` (except its evidence) and the no-air flag are
physical, so changing them needs a revision bump. The assumed eye height counts too, because it feeds a derived value.
`evidence`, `refractive_index_source` and `derived` do not.

## Imaging configurations

`imaging_configurations` (optional; needs `media_stack`) says which ways the rig can be built: which
support holds the dishes, where they sit, and which part carries the screen (the surface the image
forms on). Heights are geometric, in mm above one **reference face**. Nothing here is a z_eff: the
consumer (Citrus at START) computes that, by the formula a configuration names.

```yaml
imaging_configurations:
  reference_face:
    id: shelf_base_top           # lowercase id
    top_of_layer: shelf          # the media_stack layer (before the film) whose top face this is
    refocus_tolerance_mm: 0.3    # a screen-height change within this needs no refocus or new geometric calibration
    evidence: {note, declared_by, declared_at}
  seats:                         # what the support offers
    holder_top: {seat_type: winglet_hang, height_above_reference_mm: 8.19,
                 max_body_diameter_mm: 92, max_footprint_diameter_mm: unknown, evidence: {...}}
    base_top:   {seat_type: flat_rest, height_above_reference_mm: 0,
                 max_body_diameter_mm: unknown, max_footprint_diameter_mm: 110, evidence: {...}}
  configurations:
    gel_cup_holder:
      seat: holder_top
      support_layers: [{id: shelf_base, part_id: mount.fish_imaging.imaging_shelf_base}, {id: gasket}, ...]
      screen: {carried_by: rig_layer, layer_id: film, height_above_reference_mm: 0.06}
      under_screen_layers: [shelf, water_under_film]   # media_stack ids, projector side first
      layers_from: media_stack     # media_stack is this configuration's stack
      dish_seat_types: [winglet_hang]
      placement_tolerance_mm: 1
      z_eff_formula: paraxial_flat_layers_v1
      evidence: {...}
    frosted_dish_on_base:
      seat: base_top
      screen: {carried_by: dish, layer_id: null, height_above_reference_mm: 0}
      layers_from: null            # the layers above the screen come from the dish part and the session
      ...
  allowed_arena_assignments:       # every physically possible arena -> configuration map
    - {arena_1: gel_cup_holder, arena_2: gel_cup_holder, ...}
  evidence: {...}
```

- `seat_type` is `winglet_hang` (the dish hangs by its winglets) or `flat_rest` (the dish rests on
  its underside). hardware_library dish parts list the types they fit in `fits_seats`; a
  configuration accepts any dish whose `fits_seats` meets its `dish_seat_types` and whose footprint
  fits the seat: `dimensions.outer_diameter` ≤ `max_body_diameter_mm`, and the whole part (winglets
  included, `dimensions.winglet_tip_radius` × 2) ≤ `max_footprint_diameter_mm`. A new dish needs no
  rig-file edit. `dish_seat_types` must include its own seat's type.
- `support_layers` are the physical support parts present, bottom first, with `part_id` where
  hardware_library has the part. They are not optical layers: the light crosses only
  `under_screen_layers`.
- `screen.carried_by: rig_layer`: the screen is the media_stack film (`layer_id`), and
  `height_above_reference_mm` must equal the media_stack layers from the reference face's layer up
  to and including the film (`rigconfig.py` checks this when they are known). `layers_from` is
  `media_stack`.
- `screen.carried_by: dish`: the dish part's `screen_face` carries it, `layer_id` and `layers_from`
  are null, and `height_above_reference_mm` is a **nominal**: the dish's own screen height (its seat
  height, plus its base thickness when `screen_face.face` is `top`) must be within
  `refocus_tolerance_mm` of it, which the consumer checks per dish. For a `flat_rest` seat the
  nominal may not be below the seat. It may be negative (rev 19): a dish screened on its underside,
  resting on a seat below the reference face, carries the screen at that seat (omnifin0's
  `frosted_dish_on_solid_shelf`, -0.35). A rig-layer screen stays at or above 0. So a dish frosted on its floor (`face: top`) sits a base
  thickness above an underside nominal (about 1.59 mm on omnifin0's `base_top`), outside 0.3, and
  Citrus refuses START: the focus plane moved. Such a dish needs its own configuration, with its
  nominal at about the base thickness, not `frosted_dish_on_base`.
- `screen.carried_by: dish_insert` (rev 18): a separate part lying on the dish floor carries the
  screen, named by `screen.part_id` (a hardware_library part, installed with the rig's parts).
  `layer_id`, `layers_from` and `height_above_reference_mm` are null: the height is **derived per
  arena** by the consumer, as seat height + the dish part's `dimensions.base_thickness` + the insert
  part's thickness, because dishes differ (palm1 and palm2 by 3 mm). Citrus checks each arena's
  derived height against the screen height recorded with that arena's commissioned calibration
  (within `refocus_tolerance_mm`), not against the reference face, and refuses the configuration
  until such a calibration exists (citrus-agent, 2026-12-04). `part_id` appears only with this
  carrier.
- Seat heights may be negative: a seat below the reference face (omnifin0's solid shelf is 0.35
  below the shelf base top it replaces). The reference face is a datum, the plane where that face
  sits, and stays defined when its part is not installed.
- `under_screen_layers` names media_stack layers (before the film, in stack order) or, when
  `layers_from` is null, this configuration's `support_layers` ids (bottom first). The dish's own
  base comes from the dish part.
- `placement_tolerance_mm` is how far a dish may sit from its arena outline laterally. On omnifin0,
  more than this in `frosted_dish_on_base` means Citrus refuses START (Jeremy, 2026-12-01).
- `allowed_arena_assignments` lists every per-arena combination that can physically be built; each
  names every `media_stack` arena. A session's assignment must be one of them.

**`paraxial_flat_layers_v1`.** z_eff = n_eye × Σ tᵢ/nᵢ + e, over the layers between the screen's
fish-side face and the floor of the fish's water, with e the eye height in the fish's water (index
n_eye). That is the rule behind `media_stack.derived.*.eye_to_film_paraxial_mm`. The layer list is
built from the rig and the dish part, so that every reader builds the same one:

- Screen on a rig layer (`gel_cup_holder`): the water gap, then the dish base. The base thickness
  and index come from the dish part (`dimensions.base_thickness`, `optics.refractive_index`). The
  gap is **derived**, not listed: (seat height − screen height) − the dish's seat-to-floor drop − the
  base. On omnifin0 that is (8.19 − 0.06) − 0 − base, the same 8.13 as
  `media_stack.support.holder_top_above_film_mm`.
- Screen on the dish, `screen_face.face: underside`: the dish base only (thickness and index from the
  part).
- Screen on the dish, `screen_face.face: top` (the fish-side face, the dish floor): no layers;
  z_eff = e.
- Screen on a dish insert: no layers; z_eff = e − the insert's thickness, with e measured from the
  dish floor (the insert's top is the screen).

Everything in `imaging_configurations` except evidence is physical: a change needs a revision bump.

## Room orientation

Optional `room_orientation` says which way the canvas axes point in the room, in the operator's
frame: standing at the door, looking at the rig from above. `canvas_minus_x` and `canvas_minus_y`
are each one of `toward_operator`, `away_from_operator`, `operator_left`, `operator_right` or
`unknown`, and must be different room axes. `projector_offset_toward` is the canvas side the
projector body sits toward (`canvas_plus_x` … `canvas_minus_y`, `none`, `unknown`). Physical
except `evidence`.

## Revisions

`rig_geometry_revision` is bumped whenever a physical field changes, including
`unknown` → declared, since a recording pins what was declared. The physical fields are
everything in `projection_paths.*` and `cameras.*` except `evidence`, `mount_notes` and
`derived`, plus `rig_id` and, when present, `media_stack` (see Media stack), `imaging_configurations`
(see Imaging configurations) and `room_orientation` (except their evidence). That includes the optional `nominal_geometry`, so editing a
nominal height bumps the revision even though nothing consumes it yet. Free text
(description, provenance, evidence, notes) does not bump.

`revisions.json` records the sha256 of the physical fields for each revision
(`rigconfig.physical_digest`). `tests/test_rig_configs.py` fails when rig.yml's physical
fields do not match the entry for its revision, so a physical edit without a bump fails CI.
To change the rig:

```bash
$EDITOR rigs/<rig_id>/rig.yml                       # edit fields, rig_geometry_revision + 1
python3 rigconfig.py rigs/<rig_id>/rig.yml          # copy the printed derived values in; note the digest
$EDITOR rigs/<rig_id>/revisions.json                # add "<rev>": {physical_sha256, declared_at, change}
```

Set `last_physical_change` when the hardware itself moved, not when a declaration was added.

## Parts

Consumers that need hardware_library part values (Citrus at START: dish base thickness and index,
`fits_seats`, `screen_face`, footprint) read an **installed copy**, never a checkout (Jeremy,
2026-12-01). `rigs/<rig_id>/parts.yml` pins one commit:

```yaml
schema: {name: rig_parts, version: 1}
rig_id: omnifin0
hardware_library_commit: <full 40-character sha>   # must be on the clone's origin/main (merged)
dish_parts: [tank.fish_imaging.palm1, ...]          # the dishes the rig may use; each must declare fits_seats
evidence: {note, declared_by, declared_at}
```

The installed set is `dish_parts` plus every `part_id` rig.yml names (media_stack layers and
`imaging_configurations` support layers), plus the **dish copies**: every hardware_library
`samples/<sample_id>.yml` at the pinned commit whose `part_id` is one of `dish_parts` (calipered sizes of
one physical dish; a size a copy leaves out falls back to the part). They install as
`samples/<sample_id>.yml` under the rig's parts directory. Material samples (gel, PTFE, grease) and other
rigs' dishes are not installed (Jeremy, 2026-12-08). A copy whose `sample_id` does not name its file
refuses the install. `rig_parts.py` reads each `part.yml` from the pinned commit
with `git show` in the host config's `paths.hardware_library_clone`, so the clone's branch and working
tree do not matter; a part that is missing at that commit, or whose `part_id` does not match, refuses
the install. The parts replace `/etc/pancakebatter/parts/<rig_id>/` as a whole (root-owned 0644,
`<part_id>.yml` each) with a sidecar `parts.source`:

```
rig_id: omnifin0
hardware_library_commit: <full sha>
hardware_library_clone: <path>
manifest: <path to rigs/<rig_id>/parts.yml>
manifest_sha256: <sha256 of parts.yml>
pancakebatter_commit: <full sha>
installed: <ISO time>
parts.<part_id>.path: parts/custom/<part_id>/part.yml   # one pair per part
parts.<part_id>.sha256: <sha256 of the installed file>
samples.<sample_id>.path: samples/<sample_id>.yml      # one pair per dish copy
samples.<sample_id>.sha256: <sha256 of the installed file>
```

A recording pins the rig sidecar's `parts_sidecar_sha256` and `hardware_library_commit` with the rig
file. Changing parts.yml changes no rig.yml field, so it needs no rig_geometry_revision; it does need
a reinstall, and `--check` reports installed parts that differ from the pinned commit. Parts of a rig
that no longer pins any are removed.

## Install

`sudo ./install_host_config.sh` (via `rig_install.py`), for each `rigs[].rig_id` in the host config:

1. validates `rigs/<rig_id>/rig.yml` with `rigconfig.validate`, checks its `rig_id` names its
   directory (`rigconfig.location_errors`) and the binding with `rigconfig.validate_binding`;
   refuses on any error, before writing anything (host.yml included);
2. refuses when anything under `rigs/<rig_id>/` has uncommitted changes, or git status cannot be
   read, unless `--allow-dirty` (a recording must be able to pin a commit);
3. installs it root-owned 0644 to `/etc/pancakebatter/rigs/<rig_id>.yml`, and
   `rigs/<rig_id>/events.yml`, when the rig has one, to `/etc/pancakebatter/rigs/<rig_id>.events.yml`;
4. writes `/etc/pancakebatter/rigs/<rig_id>.yml.source`:

   ```
   source: /home/jeremy/pancakebatter/rigs/omnifin0/rig.yml
   commit: <full 40-character sha>
   installed: <ISO time>
   sha256: <sha256 of the installed rig file>
   rig_geometry_revision: <n>
   events_source: ...            # only with an events ledger
   events_sha256: <sha256 of the installed events file>
   orientation_sha256: <rigconfig.orientation_digest of the installed rig file>
   current_attestations.room_orientation: e3     # one line per attestable field; empty = none current
   ```

   (`host.yml.source` now records the full commit sha too). The last two lines are pancakebatter's
   verdict on the installed bytes: `current_attestations.<field>` lists, comma separated, the
   `attested` events whose `orientation_sha256` still equals the installed rig's
   (`rig_events.current_attestations`). Consumers copy it rather than recompute it, and trust it only
   when the sidecar's `sha256`/`events_sha256` match the files they pinned. A rig_geometry_revision
   bump alone (a picture setting, say) does not end an attestation; a change to an orientation field does;
5. removes installed rig files the host no longer binds, so a missing file means "not driven
   by this host", never "use a default";
6. when the rig has `rigs/<rig_id>/parts.yml`, installs its hardware_library parts (see Parts) before
   writing the rig sidecar, which then also records `parts_sidecar`, `parts_sidecar_sha256` and
   `hardware_library_commit`. Any part problem refuses the whole install.

`./install_host_config.sh --check` also reports stale or missing rig files.

Consumers resolve `$PANCAKEBATTER_RIG_CONFIG` (one explicit file) > `/etc/pancakebatter/rigs/<rig_id>.yml`.
A consumer that takes `rig_id` from its own configuration must also find it in the installed
host.yml `rigs:` and refuse otherwise. A recording pins `rig_id`, `rig_geometry_revision`, the
installed files' `sha256` and `events_sha256`, and the sidecar's `commit`; a rig events ledger
changes without changing rig.yml, so pinning rig.yml alone misses an appended condition.

## Consumers

Programs declare the keys they read in `schemas/consumers/<program>.json` under
`documents.rig_config` (format in `schemas/consumers/README.md`); keys must be on
`schemas/rig_config.v1.stable_keys.json`. Citrus's draft declaration is in
`schemas/consumers/citrus.json`; the README shows how Orange would declare itself.

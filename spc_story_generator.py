#!/usr/bin/env python3
"""
Generate Instagram Story slides from SPC's Day 1-3 Convective Outlooks.

Each day is checked independently and only produces slides when its highest
categorical risk is Enhanced (ENH), Moderate (MDT), or High (HIGH), OR when
SPC has drawn a hatched ("significant", ~EF2+) tornado risk area for that
day -- that can appear on days whose categorical risk is only
Marginal/Slight, so it's checked independently. A day that doesn't clear
either bar is skipped. A notification goes out only when something triggers
or the run fails; quiet runs are silent.

Data sources (public, no API key required):
  - Categorical risk polygons: SPC's own GeoJSON export, one per day
  - Map graphic: SPC's official outlook image, one per day

Colors for each risk category are read directly from the GeoJSON's own
'fill'/'stroke' properties rather than hardcoded, so this stays correct
even if SPC tweaks their palette.

Day 2 publishes the same per-hazard (tornado/wind/hail) probability layers
and hatched-tornado layer as Day 1. Day 3 only publishes a combined
categorical outlook -- no per-hazard breakdown, no hatched-tornado layer --
so its hazards slide is simply skipped. Day 4-8 isn't covered: SPC doesn't
publish a static map image for that product (it's rendered dynamically
in-browser), and its risk labels are probabilistic (15/30/40%/MDT) rather
than the ENH/MDT/HIGH categorical scheme this script's trigger is built on.
"""
import io
import json
import os
import sys
import zipfile
import datetime
from zoneinfo import ZoneInfo
import requests
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

BASE = "https://www.spc.noaa.gov/products/outlook"

# Displayed instead of UTC so viewers don't have to convert. ZoneInfo tracks
# DST automatically, so %Z always renders the correct EDT/EST.
EASTERN = ZoneInfo("America/New_York")

# Slide order for the hazards-combined slide follows SPC's own convention
# (tornado, wind, hail).
HAZARD_SUFFIXES = (
    ("torn", "TORNADO OUTLOOK"),
    ("wind", "WIND OUTLOOK"),
    ("hail", "HAIL OUTLOOK"),
)


def hazards_for_day(day):
    """Per-hazard probability layers for a given outlook day -- each has its
    own GeoJSON (for the peak percentage + its official color) and its own
    SPC map graphic. Only Day 1 and Day 2 publish these."""
    return tuple(
        (suffix, title, f"{BASE}/day{day}otlk_{suffix}.nolyr.geojson", f"{BASE}/day{day}probotlk_{suffix}.png")
        for suffix, title in HAZARD_SUFFIXES
    )


# One entry per outlook day this script checks. `sigtorn_url` is None for
# days that don't publish a hatched-tornado layer (Day 3); `hazards` is
# empty for days with no per-hazard probability breakdown (Day 3).
DAY_CONFIGS = (
    {
        "day": 1,
        "cat_url": f"{BASE}/day1otlk_cat.nolyr.geojson",
        "sigtorn_url": f"{BASE}/day1otlk_sigtorn.nolyr.geojson",
        "map_url": f"{BASE}/day1otlk.png",
        "hazards": hazards_for_day(1),
    },
    {
        "day": 2,
        "cat_url": f"{BASE}/day2otlk_cat.nolyr.geojson",
        "sigtorn_url": f"{BASE}/day2otlk_sigtorn.nolyr.geojson",
        "map_url": f"{BASE}/day2otlk.png",
        "hazards": hazards_for_day(2),
    },
    {
        "day": 3,
        "cat_url": f"{BASE}/day3otlk_cat.nolyr.geojson",
        "sigtorn_url": None,
        "map_url": f"{BASE}/day3otlk.png",
        "hazards": (),
    },
)

# Defaults to a folder OUTSIDE the repo checkout, in the runner's home
# directory -- this is the directory site/server.py serves over the
# Cloudflare Tunnel, so it needs to be a stable path that survives between
# workflow runs (unlike the repo checkout) and never gets committed to
# GitHub. See clear_output_dir() for why there's no keep-N/rotation logic:
# the site only ever shows the single latest run, no archive.
OUTPUT_DIR = os.environ.get("SPC_STORY_OUTPUT_DIR", os.path.expanduser("~/spc-outlook-site/stories"))

# Small summary of each day's top risk, written on EVERY run (trigger or not).
# The workflow publishes it to the `stories` branch so other tools (e.g. a
# phone widget) can read it without reaching SPC. Public SPC data only.
OUTLOOK_JSON = os.environ.get("SPC_OUTLOOK_JSON", os.path.expanduser("~/spc-outlook-site/outlook.json"))

NTFY_TOPIC = os.environ.get("SPC_NTFY_TOPIC")  # optional: push notification via ntfy.sh
SITE_URL = os.environ.get("SPC_STORY_SITE_URL")  # optional: Cloudflare Tunnel URL, appended to notifications

# Categories worth posting about. SPC's own DN field gives severity order,
# so we don't need to hardcode a rank -- just a trigger threshold by label.
TRIGGER_LABELS = {"ENH", "MDT", "HIGH"}

STORY_SIZE = (1080, 1920)
HTTP_HEADERS = {"User-Agent": "spc-story-bot/1.0 (personal use)"}


def fetch_geojson(url):
    r = requests.get(url, timeout=30, headers=HTTP_HEADERS)
    r.raise_for_status()
    return r.json()


def download_map_image(url):
    r = requests.get(url, timeout=30, headers=HTTP_HEADERS)
    r.raise_for_status()
    return Image.open(io.BytesIO(r.content)).convert("RGB")


def highest_risk_feature(features):
    """SPC's DN field is their own severity ranking -- just take the max."""
    if not features:
        return None
    return max(features, key=lambda f: f["properties"].get("DN", 0))


def format_effective_window(props):
    """SPC's own VALID/EXPIRE timestamps for the featured risk polygon --
    i.e. when the risk is actually in effect, which can differ from both
    the bulletin's issuance time and whenever this script happens to run.
    Shown in Eastern (instead of UTC) so viewers don't have to convert it
    themselves."""
    start = datetime.datetime.fromisoformat(props["VALID_ISO"]).astimezone(EASTERN)
    end = datetime.datetime.fromisoformat(props["EXPIRE_ISO"]).astimezone(EASTERN)
    if start.date() == end.date():
        return f"EFFECTIVE {start:%H:%M}-{end:%H:%M} {start:%Z} {start:%b %d}".upper()
    return f"EFFECTIVE {start:%b %d %H:%M} - {end:%b %d %H:%M} {end:%Z}".upper()


def has_significant_tornado_risk(sigtorn_url):
    """
    SPC's sigtorn layer is a single feature per day: DN=0 with empty
    geometry when there's no hatched area, or DN=10 (LABEL "SIGN") with
    real polygons when there is. Any nonzero DN means the hatch is present.
    """
    features = fetch_geojson(sigtorn_url).get("features", [])
    return any(f["properties"].get("DN", 0) for f in features)


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def clear_output_dir(directory):
    """
    Removes every file already in `directory` before a new run's slides are
    written. The site only ever shows the single latest run -- no archive,
    no keep-N rotation to maintain -- so the simplest correct thing is to
    empty the directory and let the new run repopulate it from scratch,
    including a fresh index.html (see write_index_html()).
    """
    if not os.path.isdir(directory):
        return
    for f in os.listdir(directory):
        path = os.path.join(directory, f)
        if os.path.isfile(path):
            os.remove(path)


def write_zip_archive(directory, stamp, image_names):
    """
    Bundles this run's images into a single spc_story_<stamp>.zip alongside
    them, so "download all" can be one link instead of a client-side
    multi-download (which mobile Safari handles unreliably) or a third-party
    JS zip library (which would need a CDN, breaking offline rendering).
    Returns the zip's filename.
    """
    zip_name = f"spc_story_{stamp}.zip"
    zip_path = os.path.join(directory, zip_name)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in image_names:
            zf.write(os.path.join(directory, name), arcname=name)
    return zip_name


def write_index_html(directory, stamp, summaries, image_names, zip_name):
    """
    Writes the download page the local site serves at `/`. Self-contained
    (no external requests, no CDN-hosted JS) so it still renders if the
    Mac's offline for a moment. Lists exactly what's on disk right now --
    nothing more -- which is guaranteed to be just this run's slides since
    clear_output_dir() wipes the directory before this is called.

    Individual image links carry `download` by default (one-click save on
    desktop/Android), but a small inline script strips that attribute on
    iOS: Safari has no API for a webpage to write directly into Photos --
    that's an intentional OS privacy restriction -- so the closest thing is
    tap-to-open-full-screen then the OS's own long-press "Add to Photos" /
    share-sheet "Save Image", which only works cleanly when the link isn't
    forced into a Files-app download instead.
    """
    stamp_dt = datetime.datetime.strptime(stamp, "%Y%m%d_%H%M").replace(tzinfo=datetime.timezone.utc)
    generated_label = stamp_dt.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M %Z")

    cards = "\n".join(
        f'''    <figure>
      <img src="{name}" alt="{name}" loading="lazy">
      <figcaption>
        <span>{name}</span>
        <a class="dl-link" href="{name}" download>Download</a>
      </figcaption>
    </figure>'''
        for name in image_names
    )
    summary_items = "\n".join(f"      <li>{s}</li>" for s in summaries)
    count_label = f"{len(image_names)} image{'s' if len(image_names) != 1 else ''}"

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Cache-Control" content="no-store">
<title>SPC Outlook Slides</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; background: #0d0f14; color: #f0f0f0;
         margin: 0; padding: 24px 16px 60px; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 4px; }}
  .generated {{ color: #9a9fa8; margin-top: 0; margin-bottom: 20px; }}
  ul.summary {{ padding-left: 20px; color: #cfd2d8; margin-bottom: 24px; }}
  .download-all {{ display: inline-block; color: #0d0f14; background: #f0f0f0; text-decoration: none;
                    padding: 12px 20px; border-radius: 999px; font-weight: 700; margin-bottom: 12px; }}
  #ios-note {{ display: none; color: #9a9fa8; font-size: 0.85rem; margin: 0 0 28px; max-width: 60ch; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 24px; }}
  figure {{ margin: 0; background: #1a1d24; border-radius: 12px; overflow: hidden; }}
  figure img {{ width: 100%; display: block; }}
  figcaption {{ display: flex; justify-content: space-between; align-items: center;
                gap: 12px; padding: 10px 14px; font-size: 0.8rem; color: #cfd2d8; }}
  figcaption span {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  figcaption a {{ flex-shrink: 0; color: #0d0f14; background: #f0f0f0; text-decoration: none;
                  padding: 6px 12px; border-radius: 999px; font-weight: 600; }}
</style>
</head>
<body>
<h1>SPC Outlook Slides</h1>
<p class="generated">Generated {generated_label}</p>
<ul class="summary">
{summary_items}
</ul>
<a class="download-all" href="{zip_name}" download>Download All ({count_label}, .zip)</a>
<p id="ios-note">On iPhone/iPad: tap an image below to open it full-screen, then tap and hold
(or use the Share button) to Save to Photos -- Safari doesn't let a webpage save straight into
Photos itself. "Download All" above saves a ZIP file instead, which lands in the Files app.</p>
<div class="grid">
{cards}
</div>
<script>
// Safari has no way for a page to write into Photos directly (deliberate
// OS restriction), so the best available flow on iOS is: open the image,
// then the OS's own long-press/share "Save Image". The `download`
// attribute pushes taps into a Files-app download instead of that flow,
// so it's removed here on iOS specifically -- desktop/Android keep the
// one-click save via `download`.
(function () {{
  var isIOS = /iP(hone|od|ad)/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (!isIOS) return;
  document.querySelectorAll("a.dl-link").forEach(function (a) {{
    a.removeAttribute("download");
  }});
  var note = document.getElementById("ios-note");
  if (note) note.style.display = "block";
}})();
</script>
</body>
</html>
"""
    with open(os.path.join(directory, "index.html"), "w") as f:
        f.write(html)


def load_font(size, bold=False):
    # Bundled font first -- this is what makes rendering identical whether
    # this runs on your Mac runner, a Linux box, or anywhere else. Don't
    # rely on system font paths (e.g. DejaVu isn't installed on macOS by
    # default, and .ttc collections need an index Pillow won't guess right).
    candidates = [
        os.path.join(SCRIPT_DIR, "fonts", f"DejaVuSans{'-Bold' if bold else ''}.ttf"),
        f"/usr/share/fonts/truetype/dejavu/DejaVuSans{'-Bold' if bold else ''}.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    # NB: ImageFont.load_default() with no size argument ignores `size`
    # entirely and returns Pillow's ancient ~10px bitmap font -- passing
    # size here is what keeps a missing bundled font a legible (if
    # inconsistent-looking) fallback instead of near-invisible text.
    return ImageFont.load_default(size=size)


MARGIN = 64
SAFE_TOP = 220  # keeps content clear of Instagram's profile/header chrome
SAFE_BOTTOM = 220  # keeps content clear of Instagram's reply-bar chrome

BG_TOP = (13, 15, 20)


STORM_HEADER_IMAGE_PATH = os.path.join(SCRIPT_DIR, "assets", "storm_header.jpg")


def storm_cloud_texture(w, h):
    """Crops/scales the bundled storm photo (assets/storm_header.jpg) to
    cover a (w, h) box -- scale to the larger ratio, then center-crop the
    overhang, same as CSS `background-size: cover` -- so it fills the
    header zone with no distortion or letterboxing regardless of the
    zone's aspect ratio."""
    src = Image.open(STORM_HEADER_IMAGE_PATH).convert("RGB")
    ratio = max(w / src.width, h / src.height)
    new_size = (int(src.width * ratio) + 1, int(src.height * ratio) + 1)
    resized = src.resize(new_size, Image.LANCZOS)
    left = (resized.width - w) // 2
    top = (resized.height - h) // 2
    cropped = resized.crop((left, top, left + w, top + h))

    # Darken uniformly so the header text (esp. the muted-gray issued-date
    # line) stays legible over the photo's brighter cloud/lightning areas.
    scrim = Image.new("RGB", (w, h), (0, 0, 0))
    return Image.blend(cropped, scrim, 0.35)


def gradient_background():
    """Full-bleed storm photo background, with a top-to-bottom darkening
    overlay on top of it (lightest near the top, where the photo's own
    detail matters most; darkest near the footer, where map borders/pills
    need to pop) -- same vertical mood as the old flat gradient, just with
    the photo showing through everywhere instead of only behind the header."""
    slide = storm_cloud_texture(*STORY_SIZE)
    h = STORY_SIZE[1]
    fade = Image.new("L", STORY_SIZE, 0)
    fdraw = ImageDraw.Draw(fade)
    for y in range(h):
        t = y / (h - 1)
        fdraw.line([(0, y), (STORY_SIZE[0], y)], fill=int(20 + 155 * t))
    slide.paste(Image.new("RGB", STORY_SIZE, BG_TOP), (0, 0), fade)
    return slide


def fit_font(draw, text, max_width, size, bold=False, min_size=22, step=2):
    """Shrinks the point size until `text` fits max_width on one line."""
    font = load_font(size, bold=bold)
    while size > min_size:
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            break
        size -= step
        font = load_font(size, bold=bold)
    return font


def _hex_to_rgb(hex_color):
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def draw_shadow_rect(slide, box, radius=0, blur=22, opacity=110, offset=(0, 10), color=None):
    """Soft glow/shadow behind a rect/pill so flat color blocks read as
    layered UI instead of construction-paper cutouts. Drawn on a separate
    RGBA layer and blurred before compositing, since ImageDraw has no
    native blur. On this near-black background a plain black shadow is
    nearly invisible, so callers pass the element's own accent color for a
    soft glow instead -- that's the version that actually shows up here."""
    glow_rgb = _hex_to_rgb(color) if color else (0, 0, 0)
    shadow = Image.new("RGBA", slide.size, (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sx0, sy0 = box[0][0] + offset[0], box[0][1] + offset[1]
    sx1, sy1 = box[1][0] + offset[0], box[1][1] + offset[1]
    fill = glow_rgb + (opacity,)
    if radius:
        sdraw.rounded_rectangle([(sx0, sy0), (sx1, sy1)], radius=radius, fill=fill)
    else:
        sdraw.rectangle([(sx0, sy0), (sx1, sy1)], fill=fill)
    shadow = shadow.filter(ImageFilter.GaussianBlur(blur))
    slide.paste(Image.new("RGB", slide.size, glow_rgb), (0, 0), shadow)


def draw_tracked_text(draw, xy, text, font, fill, tracking=4):
    """Letter-spaced text -- PIL has no native tracking, so this walks the
    string and advances by each glyph's own width plus `tracking` px.
    Used for small uppercase eyebrow/label text, where extra spacing reads
    as more deliberate than the font's default cramped kerning."""
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        bbox = draw.textbbox((0, 0), ch, font=font)
        x += (bbox[2] - bbox[0] if ch != " " else font.size * 0.35) + tracking


def _header_geometry(draw, title):
    """Title font/bbox plus the y where the header content block ends --
    shared by draw_header (to actually draw it) and by callers that need to
    size the storm-texture zone *before* the real background exists yet."""
    max_w = STORY_SIZE[0] - 2 * MARGIN
    title_font = fit_font(draw, title, max_w, 80, bold=True)
    title_bbox = draw.textbbox((0, 0), title, font=title_font)
    content_y = SAFE_TOP + 30 + 42 + (title_bbox[3] - title_bbox[1]) + 18 + 32 + 44
    return title_font, title_bbox, content_y


def draw_header(draw, title, issued_label, accent_hex, day_eyebrow="SPC DAY 1 CONVECTIVE OUTLOOK"):
    eyebrow_font = load_font(28, bold=True)
    sub_font = load_font(32)
    title_font, title_bbox, _ = _header_geometry(draw, title)

    y = SAFE_TOP
    draw.rectangle([(MARGIN, y), (MARGIN + 64, y + 8)], fill=accent_hex)
    y += 30
    draw_tracked_text(draw, (MARGIN, y), day_eyebrow, eyebrow_font, accent_hex, tracking=3)
    y += 42

    draw.text((MARGIN, y - title_bbox[1]), title, font=title_font, fill="white")
    y += (title_bbox[3] - title_bbox[1]) + 18

    draw.text((MARGIN, y), issued_label, font=sub_font, fill="#9a9fa8")
    y += 32 + 44
    return y  # y where header content ends


def matte_metal_texture(w, h, accent_hex):
    """Brushed-metal panel tinted with the risk category's own color: a
    horizontally-smoothed noise field for the brushed grain (shrink
    horizontally then stretch back -- blurs across the grain direction
    while keeping vertical detail, the cheap way to fake anisotropic
    brushing without a custom kernel), plus a soft diagonal light sheen.
    Blended onto the flat accent color with soft-light so the banner still
    reads as that risk color, just as a physical panel instead of a flat fill."""
    grain = Image.effect_noise((w, h), 30)
    streaky = grain.resize((max(1, w // 50), h), Image.BILINEAR).resize((w, h), Image.BILINEAR)
    streaky = ImageOps.autocontrast(streaky, cutoff=1)

    # Diagonal sheen: a vertical soft band rendered into an oversized canvas,
    # rotated, then cropped back down -- simplest way to get an angled
    # gradient without hand-rolling per-pixel trig.
    grad = Image.new("L", (w * 2, h * 2), 0)
    gdraw = ImageDraw.Draw(grad)
    band_x = w * 2 * 0.35
    for x in range(int(band_x - w * 0.5), int(band_x + w * 0.5)):
        val = int(255 * max(0, 1 - abs(x - band_x) / (w * 0.5)))
        gdraw.line([(x, 0), (x, h * 2)], fill=val)
    grad = grad.rotate(20, resample=Image.BICUBIC)
    left, top = (grad.width - w) // 2, (grad.height - h) // 2
    sheen = grad.crop((left, top, left + w, top + h)).filter(ImageFilter.GaussianBlur(30))

    metal_l = ImageChops.screen(streaky, sheen.point(lambda p: int(p * 0.5)))
    metal_l = ImageOps.autocontrast(metal_l, cutoff=1)
    metal_rgb = Image.merge("RGB", (metal_l, metal_l, metal_l))

    flat = Image.new("RGB", (w, h), _hex_to_rgb(accent_hex))
    textured = ImageChops.soft_light(flat, metal_rgb)

    # Faint bevel: darken the top/bottom few px so the panel reads as
    # slightly recessed/embossed rather than a texture floating on top.
    edge = max(6, h // 12)
    bevel = Image.new("L", (w, h), 255)
    bdraw = ImageDraw.Draw(bevel)
    for i in range(edge):
        shade = int(255 * (0.55 + 0.45 * i / edge))
        bdraw.line([(0, i), (w, i)], fill=shade)
        bdraw.line([(0, h - 1 - i), (w, h - 1 - i)], fill=shade)
    return ImageChops.multiply(textured, Image.merge("RGB", (bevel, bevel, bevel)))


def draw_footer(draw, accent_hex, top=None):
    label_font = load_font(30, bold=True)
    pill_top = STORY_SIZE[1] - SAFE_BOTTOM - 76 if top is None else top
    text = "FULL OUTLOOK @ spc.noaa.gov"
    bbox = draw.textbbox((0, 0), text, font=label_font)
    text_w = bbox[2] - bbox[0]
    pill_w = text_w + 80
    pill = [(MARGIN, pill_top), (MARGIN + pill_w, pill_top + 76)]
    draw.rounded_rectangle(pill, radius=38, outline=accent_hex, width=3)
    draw.text((MARGIN + 40, pill_top + 22), text, font=label_font, fill=accent_hex)


def paste_bordered_map(slide, draw, map_img, x, y, w, h, accent_hex, border_w=3):
    """Scales `map_img` to fit within (w, h) -- preserving aspect ratio -- and
    pastes it centered in that box with a colored border. Returns the actual
    rendered (width, height), which is usually smaller than the box on
    whichever axis wasn't the binding constraint."""
    ratio = min(w / map_img.width, h / map_img.height)
    new_size = (int(map_img.width * ratio), int(map_img.height * ratio))
    resized = map_img.resize(new_size, Image.LANCZOS)
    pos = (x + (w - new_size[0]) // 2, y)
    border = [
        (pos[0] - border_w, pos[1] - border_w),
        (pos[0] + new_size[0] + border_w, pos[1] + new_size[1] + border_w),
    ]
    draw_shadow_rect(slide, border, radius=10, blur=26, opacity=110, offset=(0, 12), color=accent_hex)
    draw.rectangle(border, outline=accent_hex, width=border_w)
    slide.paste(resized, pos)
    return new_size


def draw_hazard_pill(slide, draw, x, y, text, fill_hex, font_size, max_w):
    """A filled, rounded percentage badge (e.g. '45% WIND RISK') used above
    each hazard's mini-map in the combined hazards slide."""
    font = fit_font(draw, text, max_w - 40, font_size, bold=True)
    bbox = draw.textbbox((0, 0), text, font=font)
    pill_h = int(font_size * 1.6)
    pill_w = min(max_w, bbox[2] - bbox[0] + 40)
    pill_box = [(x, y), (x + pill_w, y + pill_h)]
    draw_shadow_rect(slide, pill_box, radius=pill_h // 2, blur=16, opacity=110, offset=(0, 6), color=fill_hex)
    draw.rounded_rectangle(pill_box, radius=pill_h // 2, fill=fill_hex)
    draw.text((x + 20, y + pill_h // 2 - (bbox[3] - bbox[1]) // 2 - bbox[1]), text, font=font, fill="black")
    return pill_h


def make_hero_map_slide(map_img, title, issued_label, banner_text, accent_hex, effective_text,
                         day_eyebrow="SPC DAY 1 CONVECTIVE OUTLOOK"):
    """
    Shared layout for the categorical outlook slide: header, a full-width
    colored banner (the categorical risk label), a prominent effective-time
    callout, and SPC's map graphic.
    """
    slide = gradient_background()
    draw = ImageDraw.Draw(slide)

    content_y = draw_header(draw, title, issued_label, accent_hex, day_eyebrow)

    # Hero banner sits right under the header, full width, so it reads as
    # the headline of the slide rather than an afterthought at the bottom.
    banner_top = content_y
    banner_h = 190
    draw_shadow_rect(slide, [(0, banner_top), (STORY_SIZE[0], banner_top + banner_h)],
                      radius=0, blur=34, opacity=130, offset=(0, 14), color=accent_hex)
    slide.paste(matte_metal_texture(STORY_SIZE[0], banner_h, accent_hex), (0, banner_top))
    banner_font = fit_font(draw, banner_text, STORY_SIZE[0] - 2 * MARGIN, 72, bold=True)
    bbox = draw.textbbox((0, 0), banner_text, font=banner_font)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((STORY_SIZE[0] - text_w) // 2, banner_top + (banner_h - text_h) // 2 - bbox[1]),
        banner_text, font=banner_font, fill="black",
    )

    # Called out as its own bold, bordered pill right under the banner --
    # not buried in the small subtitle -- since when the risk window opens
    # and closes matters as much as the category itself.
    eff_top = banner_top + banner_h + 30
    eff_font = fit_font(draw, effective_text, STORY_SIZE[0] - 2 * MARGIN - 64, 40, bold=True)
    eff_bbox = draw.textbbox((0, 0), effective_text, font=eff_font)
    eff_text_w, eff_text_h = eff_bbox[2] - eff_bbox[0], eff_bbox[3] - eff_bbox[1]
    eff_pill_h = eff_text_h + 48
    eff_pill_w = eff_text_w + 64
    eff_pill = [
        ((STORY_SIZE[0] - eff_pill_w) // 2, eff_top),
        ((STORY_SIZE[0] + eff_pill_w) // 2, eff_top + eff_pill_h),
    ]
    draw_shadow_rect(slide, eff_pill, radius=eff_pill_h // 2, blur=18, opacity=110, offset=(0, 6), color=accent_hex)
    draw.rounded_rectangle(eff_pill, radius=eff_pill_h // 2, fill="#1a1d24", outline=accent_hex, width=4)
    draw.text(
        ((STORY_SIZE[0] - eff_text_w) // 2, eff_top + (eff_pill_h - eff_text_h) // 2 - eff_bbox[1]),
        effective_text, font=eff_font, fill="white",
    )

    # Map is sized by width (its aspect ratio is always wider than tall) and
    # packed directly beneath the effective-time pill -- the footer then
    # follows right after the image instead of being pinned to the bottom
    # of the canvas, so there's no dead void regardless of image proportions.
    map_top = eff_top + eff_pill_h + 40
    max_w = STORY_SIZE[0] - 2 * MARGIN
    max_h_cap = STORY_SIZE[1] - SAFE_BOTTOM - 76 - 56 - map_top
    _, new_h = paste_bordered_map(slide, draw, map_img, MARGIN, map_top, max_w, max_h_cap, accent_hex, border_w=6)

    footer_top = map_top + new_h + 56
    draw_footer(draw, accent_hex, top=min(footer_top, STORY_SIZE[1] - SAFE_BOTTOM - 76))
    return slide


def make_hazards_combined_slide(hazard_data, issued_label, day_eyebrow="SPC DAY 1 CONVECTIVE OUTLOOK",
                                 title="HAZARD PROBABILITIES"):
    """
    One slide covering every hazard (tornado/wind/hail) that has a
    probability area today -- each hazard's own SPC map (with its own
    color-key legend baked in) plus a pill showing its peak percentage.

    - 3 hazards: the most prominent (highest DN) gets a full-width hero
      card on top; the other two sit side by side below it.
    - 1-2 hazards: stacked, full width, centered in the available space.

    `hazard_data` is a list of (title, map_img, pct_display, fill_hex, dn).
    """
    slide = gradient_background()
    draw = ImageDraw.Draw(slide)
    content_y = draw_header(draw, title, issued_label, "#9a9fa8", day_eyebrow)

    max_w = STORY_SIZE[0] - 2 * MARGIN
    footer_zone_top = STORY_SIZE[1] - SAFE_BOTTOM - 76 - 40
    available = footer_zone_top - content_y
    n = len(hazard_data)

    if n <= 2:
        pill_h_est, gap_after_pill, inter_card_gap = 64, 14, 28
        total_gaps = inter_card_gap * (n - 1)
        map_h = max(180, min(380, (available - total_gaps - n * (pill_h_est + gap_after_pill)) // max(n, 1)))
        total_content_h = n * (pill_h_est + gap_after_pill + map_h) + total_gaps

        y = content_y + max(0, (available - total_content_h) // 2)
        for _title, map_img, pct_display, fill_hex, _dn in hazard_data:
            ph = draw_hazard_pill(slide, draw, MARGIN, y, pct_display.upper(), fill_hex, 40, max_w)
            y += ph + gap_after_pill
            paste_bordered_map(slide, draw, map_img, MARGIN, y, max_w, map_h, fill_hex)
            y += map_h + inter_card_gap
        footer_top = y - inter_card_gap + 30

    else:
        # Hero (most prominent hazard) full width on top, the other two
        # side by side below -- the columns' width fixes their map height
        # via aspect ratio, so that part of the layout doesn't flex; only
        # the hero's height flexes to fill whatever budget remains.
        ordered = sorted(hazard_data, key=lambda h: h[4], reverse=True)
        hero, rest = ordered[0], ordered[1:]

        col_gap = 28
        col_w = (max_w - col_gap) // 2
        col_map_h = int(col_w / hero[1].width * hero[1].height)
        col_pill_h_est = 54
        row_gap = 36
        bottom_block_h = col_pill_h_est + 12 + col_map_h

        hero_pill_h_est, hero_gap = 70, 16
        hero_map_h = max(220, min(520, available - row_gap - bottom_block_h - hero_pill_h_est - hero_gap))
        total_content_h = hero_pill_h_est + hero_gap + hero_map_h + row_gap + bottom_block_h

        y = content_y + max(0, (available - total_content_h) // 2)
        ph = draw_hazard_pill(slide, draw, MARGIN, y, hero[2].upper(), hero[3], 44, max_w)
        y += ph + hero_gap
        paste_bordered_map(slide, draw, hero[1], MARGIN, y, max_w, hero_map_h, hero[3])
        y += hero_map_h + row_gap

        x = MARGIN
        row_top = y
        col_bottom = row_top
        for _title, map_img, pct_display, fill_hex, _dn in rest:
            ph2 = draw_hazard_pill(slide, draw, x, row_top, pct_display.upper(), fill_hex, 30, col_w)
            cy = row_top + ph2 + 12
            paste_bordered_map(slide, draw, map_img, x, cy, col_w, col_map_h, fill_hex)
            col_bottom = max(col_bottom, cy + col_map_h)
            x += col_w + col_gap
        footer_top = col_bottom + 30

    draw_footer(draw, "#9a9fa8", top=min(footer_top, STORY_SIZE[1] - SAFE_BOTTOM - 76))
    return slide


def send_text_notification(message):
    if not NTFY_TOPIC:
        return
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "SPC Outlook"},
            timeout=10,
        )
    except requests.RequestException as e:
        print(f"ntfy text notification failed: {e}", file=sys.stderr)


def notify(message):
    """
    Single text-only ntfy notification -- no attachments, so a multi-slide
    run is one push instead of one-per-slide. Slides themselves live on the
    `stories` branch (and an iOS Shortcut pulls the latest set from there),
    so ntfy only needs to announce the outcome. Only called on an ENH+ trigger
    or a failed run; quiet runs stay silent.
    """
    send_text_notification(message)
    if sys.platform == "darwin":
        # Local fallback if this happens to run on the Mac itself (not your phone).
        safe_msg = message.replace('"', "'")
        os.system(f'osascript -e \'display notification "{safe_msg}" with title "SPC Outlook"\'')


def check_day(day_cfg):
    """Fetches this day's categorical outlook (and its hatched-tornado
    layer, if it publishes one) and reports whether it clears the trigger
    bar. Returns (top_feature, top_label, sig_tornado, triggered)."""
    top = highest_risk_feature(fetch_geojson(day_cfg["cat_url"]).get("features", []))
    top_label = top["properties"].get("LABEL") if top else None

    sig_tornado = False
    if day_cfg["sigtorn_url"]:
        sig_tornado = has_significant_tornado_risk(day_cfg["sigtorn_url"])

    triggered = top_label in TRIGGER_LABELS or sig_tornado
    return top, top_label, sig_tornado, triggered


def outlook_entry(top, sig_tornado):
    """One day's summary for outlook.json. Every field but `sigtorn` can be
    None (e.g. SPC returned no features at all)."""
    props = top["properties"] if top else {}
    return {
        "label": props.get("LABEL"),
        "name": props.get("LABEL2"),
        "dn": props.get("DN", 0),
        "fill": props.get("fill"),
        "issued": props.get("ISSUE_ISO"),
        "valid": props.get("VALID_ISO"),
        "expire": props.get("EXPIRE_ISO"),
        "sigtorn": sig_tornado,
    }


def write_outlook_json(path, days, now):
    """Atomic write, so a reader never sees a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"checked": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "days": days}, f, indent=1)
    os.replace(tmp, path)


def build_day_slides(day_cfg, top):
    """Builds this day's hero map slide plus (if this day publishes
    per-hazard probability layers and any have area today) its hazards
    slide. Returns (list of (suffix, slide) pairs, risk_display)."""
    day = day_cfg["day"]
    props = top["properties"]
    issue_dt = datetime.datetime.fromisoformat(props["ISSUE_ISO"]).astimezone(EASTERN)
    issued_label = f"Day {day} Outlook -- Issued {issue_dt:%Y-%m-%d %H:%M} {issue_dt:%Z}"
    effective_text = format_effective_window(props)
    risk_display = props.get("LABEL2", props["LABEL"])
    day_eyebrow = f"SPC DAY {day} CONVECTIVE OUTLOOK"
    hero_title = "SEVERE WEATHER OUTLOOK" if day == 1 else f"DAY {day} OUTLOOK"

    map_img = download_map_image(day_cfg["map_url"])
    slides = [(f"day{day}_map", make_hero_map_slide(
        map_img, hero_title, issued_label, risk_display.upper(),
        props.get("fill", "#9a9fa8"), effective_text, day_eyebrow,
    ))]

    hazard_data = []
    for _suffix, title, geojson_url, image_url in day_cfg["hazards"]:
        hz_top = highest_risk_feature(fetch_geojson(geojson_url).get("features", []))
        # On a quiet day SPC still returns one feature -- a DN=0 placeholder
        # (e.g. LABEL "Less Than 2% All Areas") with no fill/stroke color --
        # rather than an empty features list. DN=0 is SPC's own convention
        # for "nothing drawn" (see has_significant_tornado_risk), so treat
        # it the same as no feature at all instead of trying to render it.
        if not hz_top or not hz_top["properties"].get("DN"):
            continue  # no probability area for this hazard today -- skip it
        hz_props = hz_top["properties"]
        hz_display = hz_props.get("LABEL2", hz_props.get("LABEL", "?"))
        hz_img = download_map_image(image_url)
        hazard_data.append((title, hz_img, hz_display, hz_props.get("fill", "#9a9fa8"), hz_props.get("DN", 0)))

    if hazard_data:
        slides.append((f"day{day}_hazards", make_hazards_combined_slide(
            hazard_data, issued_label, day_eyebrow, f"DAY {day} HAZARD PROBABILITIES",
        )))

    return slides, risk_display


def main():
    now = datetime.datetime.utcnow()
    slides = []
    summaries = []
    outlook = {}

    for day_cfg in DAY_CONFIGS:
        day = day_cfg["day"]
        top, top_label, sig_tornado, triggered = check_day(day_cfg)
        outlook[str(day)] = outlook_entry(top, sig_tornado)

        if not triggered:
            summaries.append(f"Day {day} '{top_label or 'none'}' -- below Enhanced, no hatched tornado risk.")
            continue

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        day_slides, risk_display = build_day_slides(day_cfg, top)
        slides.extend(day_slides)

        reason = risk_display
        if top_label not in TRIGGER_LABELS and sig_tornado:
            reason = f"{risk_display} (hatched significant tornado risk)"
        summaries.append(f"Day {day}: {reason}.")

    write_outlook_json(OUTLOOK_JSON, outlook, now)

    if not slides:
        print(" ".join(summaries))  # quiet run: log only, no notification
        return

    # New slides are ready -- wipe whatever the last run left behind first,
    # so the site never briefly (or permanently, if a later step fails)
    # shows a mix of two different runs' images.
    clear_output_dir(OUTPUT_DIR)

    stamp = now.strftime("%Y%m%d_%H%M")
    image_names = []
    for i, (suffix, slide) in enumerate(slides, start=1):
        name = f"spc_story_{stamp}_{i}_{suffix}.png"
        path = os.path.join(OUTPUT_DIR, name)
        slide.save(path)
        print(f"Saved {path}")
        image_names.append(name)

    zip_name = write_zip_archive(OUTPUT_DIR, stamp, image_names)
    write_index_html(OUTPUT_DIR, stamp, summaries, image_names, zip_name)

    print(" ".join(summaries))
    message = "🚨 Outlook images generated!"
    if SITE_URL:
        message += f" {SITE_URL}"
    notify(message)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Failed runs must not be silent now that quiet runs don't notify.
        notify(f"⚠️ SPC Outlook run failed: {type(e).__name__}: {e}")
        raise

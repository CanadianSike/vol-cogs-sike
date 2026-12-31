"""Pack storage, zip validation, and JSON state for the emojimanager cog.

Packs are admin-uploaded zips stored locally on the bot host under emojimanager/packs/
(never committed to git — see .gitignore). A pack is a flat zip of emoji images
(png/gif/jpg, <= 256 KiB each — Discord's cap) plus an optional manifest.json:

    {"name": "Christmas", "nickname": "\U0001f384", "decorate": "\U0001f384",
     "keywords": ["christmas", "xmas"], "reactions": ["christmas_pepe"]}

Emoji names come from image filenames (christmas_tree.png -> :christmas_tree:).
Runtime state (active packs, created emoji ids, panel message ids, nickname
baseline) lives in emojimanager_state.json next to this file.
"""
import io
import json
import os
import re
import tempfile
import zipfile

COG_DIR = os.path.dirname(os.path.abspath(__file__))
PACKS_DIR = os.path.join(COG_DIR, "packs")
STATE_PATH = os.path.join(COG_DIR, "emojimanager_state.json")

MAX_EMOJI_BYTES = 256 * 1024        # Discord hard cap per emoji
MAX_PACK_EMOJIS = 50
MAX_ZIP_BYTES = 10 * 1024 * 1024
IMAGE_EXTS = ("png", "gif", "jpg", "jpeg")   # Discord accepts these for upload

_NAME_BAD = re.compile(r"[^a-z0-9_]+")
MAGIC = ((b"\x89PNG", "png"), (b"GIF8", "gif"), (b"\xff\xd8", "jpg"))


class PackError(Exception):
    """User-facing pack validation failure."""


def sanitize_name(raw) -> str:
    """Discord-safe emoji name: lowercase [a-z0-9_], 2-32 chars."""
    name = _NAME_BAD.sub("_", str(raw).strip().lower())
    name = re.sub(r"_+", "_", name).strip("_")
    return name[:32]


def _detect(data: bytes):
    for magic, ext in MAGIC:
        if data.startswith(magic):
            return ext
    return None


def _default_state() -> dict:
    return {"guilds": {}}


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            loaded = json.load(fh)
    except (OSError, ValueError):
        loaded = {}
    state = _default_state()
    if isinstance(loaded.get("guilds"), dict):
        state["guilds"] = loaded["guilds"]
    return state


def save_state(state: dict) -> None:
    os.makedirs(COG_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=COG_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1)
        os.replace(tmp, STATE_PATH)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def guild_state(state: dict, guild_id) -> dict:
    """Per-guild state dict with all keys guaranteed present."""
    gs = state["guilds"].setdefault(str(guild_id), {})
    gs.setdefault("active", [])
    gs.setdefault("pack_emojis", {})
    gs.setdefault("panel_message_id", None)
    gs.setdefault("panel_channel_id", None)
    gs.setdefault("nick_base", None)
    gs.setdefault("nick_captured", False)
    return gs


def ensure_dirs() -> None:
    os.makedirs(PACKS_DIR, exist_ok=True)


def _entries(zf: zipfile.ZipFile):
    """Yield (basename, bytes) for real files; flatten one wrapper folder; skip junk."""
    names = [n for n in zf.namelist() if not n.endswith("/") and "__MACOSX" not in n]
    root_images = any("/" not in n and n.rsplit(".", 1)[-1].lower() in IMAGE_EXTS for n in names)
    flatten = False
    if names and not root_images and all("/" in n for n in names):
        prefixes = {n.split("/", 1)[0] for n in names}
        flatten = len(prefixes) == 1
    for n in names:
        base = n.split("/", 1)[1] if flatten and "/" in n else n.rsplit("/", 1)[-1]
        yield base, zf.read(n)


def _manifest_from(zf: zipfile.ZipFile) -> dict:
    for base, blob in _entries(zf):
        if base == "manifest.json":
            try:
                data = json.loads(blob.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise PackError("manifest.json is not valid JSON")
            if not isinstance(data, dict):
                raise PackError("manifest.json must be a JSON object")
            return data
    return {}


def _images_from(zf: zipfile.ZipFile, strict: bool):
    """Extract emoji images. strict=True raises on bad entries (upload path);
    strict=False skips broken ones (stored-pack read path)."""
    images = []
    seen = set()
    for base, blob in _entries(zf):
        if base == "manifest.json":
            continue
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext not in IMAGE_EXTS:
            continue
        kind = _detect(blob)
        if kind is None:
            if strict:
                raise PackError(f"{base}: not a valid PNG/GIF/JPEG image")
            continue
        if len(blob) > MAX_EMOJI_BYTES:
            if strict:
                raise PackError(f"{base}: {len(blob):,} bytes — over the 256 KiB emoji cap")
            continue
        ename = sanitize_name(base.rsplit(".", 1)[0])
        if len(ename) < 2:
            if strict:
                raise PackError(f"{base}: emoji name needs 2+ chars (a-z, 0-9, underscore)")
            continue
        if ename in seen:
            if strict:
                raise PackError(f"duplicate emoji name: {ename}")
            continue
        seen.add(ename)
        images.append((ename, blob, kind == "gif"))
    return images


def validate_zip(data: bytes):
    """Validate an uploaded pack zip -> (manifest, images). Raises PackError."""
    if not data:
        raise PackError("the zip is empty")
    if len(data) > MAX_ZIP_BYTES:
        raise PackError(f"zip too large: {len(data):,} bytes (max {MAX_ZIP_BYTES:,})")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PackError("that file is not a valid zip archive")
    with zf:
        manifest = _manifest_from(zf)
        images = _images_from(zf, strict=True)
    if not images:
        raise PackError("no emoji images in the zip (png/gif/jpg)")
    if len(images) > MAX_PACK_EMOJIS:
        raise PackError(f"{len(images)} emojis — over the per-pack cap of {MAX_PACK_EMOJIS}")
    return manifest, images


def save_pack(filename: str, data: bytes) -> str:
    """Validate + store an uploaded zip. Returns the sanitized pack name."""
    _manifest, _images = validate_zip(data)  # validate before touching disk
    pack_name = sanitize_name(filename.rsplit(".", 1)[0] if "." in filename else filename)
    if not pack_name:
        raise PackError("could not derive a pack name from the filename")
    ensure_dirs()
    with open(os.path.join(PACKS_DIR, pack_name + ".zip"), "wb") as fh:
        fh.write(data)
    return pack_name


def delete_pack(pack_name: str) -> bool:
    """Remove a stored pack zip. Returns True if a file was deleted."""
    name = sanitize_name(pack_name)
    if not name:
        return False
    path = os.path.join(PACKS_DIR, name + ".zip")
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def list_packs() -> dict:
    """{pack_name: manifest} for every stored zip, sorted by name."""
    ensure_dirs()
    out = {}
    for fn in sorted(os.listdir(PACKS_DIR)):
        if not fn.lower().endswith(".zip"):
            continue
        name = sanitize_name(fn[:-4])
        if not name:
            continue
        try:
            with zipfile.ZipFile(os.path.join(PACKS_DIR, fn)) as zf:
                out[name] = _manifest_from(zf)
        except (OSError, zipfile.BadZipFile, PackError):
            out[name] = {}
    return out


def read_pack_images(pack_name: str):
    """(manifest, images) for a stored pack. Raises PackError if missing/broken."""
    name = sanitize_name(pack_name)
    path = os.path.join(PACKS_DIR, name + ".zip")
    if not os.path.exists(path):
        raise PackError(f"pack '{name}' not found")
    try:
        with zipfile.ZipFile(path) as zf:
            manifest = _manifest_from(zf)
            images = _images_from(zf, strict=False)
    except zipfile.BadZipFile:
        raise PackError(f"pack '{name}' is corrupt")
    if not images:
        raise PackError(f"pack '{name}' contains no usable images")
    return manifest, images
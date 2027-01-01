"""Read-only FSX boat discovery and conservative model/livery association."""
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
import hashlib
import os
import re
import struct

from PIL import Image


@dataclass(frozen=True)
class Vessel:
    family: Path
    model: Path
    texture: Path
    name: str
    thumbnail: Path | None = None

    @property
    def key(self):
        return str(self.model), str(self.texture)

    @property
    def label(self):
        return f"{self.family.name} / {self.name}"

    @property
    def output_name(self):
        # Distinct even when different model or texture names sanitize identically.
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.label).strip("_-").lower()[:80] or "vessel"
        digest = hashlib.sha256("\0".join(self.key).encode("utf-8")).hexdigest()[:12]
        return f"{slug}_{digest}"


def children(path):
    return sorted(path.iterdir(), key=lambda p: (p.name.casefold(), p.name))


def named(path, name, *, directory=False):
    matches = [p for p in children(path) if p.name.casefold() == name.casefold()
               and (p.is_dir() if directory else p.is_file())]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous case-insensitive name {name!r} in {path}")
    return matches[0] if matches else None


def safe_name(value):
    value = value.strip().strip('"').strip("'")
    if value in (".", "..") or any(c in value for c in "/\\:\0"):
        raise ValueError(f"Invalid FSX filename or variant {value!r}")
    return value


def read_cfg(path):
    """FSX INI dialect: BOM/Windows encoding, comments, case-insensitive keys."""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        txt = raw.decode("utf-16")
    else:
        try:
            txt = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = raw.decode("cp1252", errors="replace")
    sections = {}
    section = None
    for line in txt.splitlines():
        line = line.strip()
        if not line or line.startswith((";", "#", "//")):
            continue
        if line.startswith("[") and "]" in line:
            section = sections.setdefault(line[1:line.index("]")].strip().casefold(), {})
        elif section is not None and "=" in line:
            key, val = line.split("=", 1)
            # FSX uses // and ; comments, also after a value.
            val = re.split(r"\s*(?://|;)", val, maxsplit=1)[0].strip()
            section[key.strip().casefold()] = val.strip('"').strip("'")
    return sections


def is_variant(name, prefix):
    name = name.casefold()
    return name == prefix or name.startswith(prefix + ".")


def suffix(name):
    return name.split(".", 1)[1].casefold() if "." in name else ""


def resolve_model(folder):
    cfg = named(folder, "model.cfg")
    if cfg:
        normal = safe_name(read_cfg(cfg).get("models", {}).get("normal", ""))
        if normal:
            if not normal.lower().endswith(".mdl"):
                normal += ".mdl"
            p = named(folder, normal)
            if p is None:
                raise ValueError(f"{cfg}: normal model {normal!r} not found")
            return p.resolve()
    models = [p for p in children(folder) if p.is_file() and p.suffix.casefold() == ".mdl"]
    if len(models) != 1:
        raise ValueError(f"{folder}: expected one MDL or a model.cfg [models] normal= entry, found {len(models)}")
    return models[0].resolve()


PREVIEW_EXTS = frozenset((".png", ".jpg", ".jpeg", ".bmp", ".dds"))
GENERATED_THUMBNAIL_PREFIX = "XPShipStudio_"
GENERATED_THUMBNAIL_TAG = "XP_Ship_Studio_FSX_Thumbnail"

PREVIEW_WORDS = frozenset(("thumbnail", "thumb", "preview", "screenshot"))
TEXTURE_WORDS = frozenset(("lm", "lit", "night", "diffuse", "albedo", "spec", "specular",
                           "bump", "normal", "nrm", "metallic", "roughness", "ao"))


def normalized_name(value):
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def model_texture_stems(model):
    """Read the FSX MDLX TEXT table without loading geometry or calling Studio.

    None signals an unrecognised/truncated model. A missing or unrecognised
    table does not grant permission to use arbitrary texture directory images.
    """
    try:
        with Path(model).open("rb") as stream:
            end = os.fstat(stream.fileno()).st_size
            header = stream.read(12)
            if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"MDLX":
                return None

            def chunks(start, limit):
                pos = start
                while pos + 8 <= limit:
                    stream.seek(pos)
                    chunk = stream.read(8)
                    if len(chunk) != 8:
                        return
                    tag, length = struct.unpack("<4sI", chunk)
                    payload = pos + 8
                    if payload + length > limit:
                        return
                    yield tag, payload, length
                    pos = payload + length

            for tag, start, length in chunks(12, end):
                if tag != b"MDLD":
                    continue
                for child_tag, child_start, child_length in chunks(start, start + length):
                    if child_tag != b"TEXT":
                        continue
                    # MDLX texture references are fixed 64-byte records.
                    if child_length % 64 or child_length > 8 * 1024 * 1024:
                        return None
                    stream.seek(child_start)
                    data = stream.read(child_length)
                    if len(data) != child_length:
                        return None
                    names = set()
                    for offset in range(0, child_length, 64):
                        raw = data[offset:offset + 64].split(b"\0", 1)[0]
                        name = raw.decode("latin1").replace("\\", "/").rsplit("/", 1)[-1]
                        if name:
                            names.add(Path(name).stem.casefold())
                    return names
    except OSError:
        return None
    return None


def choose_image(folder, exts, texture_stems, *, identifiers=(), generic=True,
                 allow_identifier=True):
    """Select only an identifiable preview; never fall back to a texture atlas.

    Explicit preview names are allowed in texture folders. Identifier-based
    matching there requires a readable MDLX texture table.
    """
    allowed = PREVIEW_EXTS.intersection(s.casefold() for s in exts)
    ids = {normalized_name(v) for v in identifiers if v}
    refs = texture_stems or set()
    choices = []
    for p in children(folder):
        if not p.is_file() or p.suffix.casefold() not in allowed:
            continue
        if p.name.casefold().startswith(GENERATED_THUMBNAIL_PREFIX.casefold()):
            continue
        stem = p.stem.casefold()
        words = set(re.findall(r"[a-z0-9]+", stem))
        if stem in refs or words.intersection(TEXTURE_WORDS):
            continue
        explicit = any(word in PREVIEW_WORDS or
                       re.fullmatch(r"(?:thumbnail|thumb|preview|screenshot)\d+", word)
                       for word in words)
        identity = normalized_name(stem) in ids
        # Permit names such as "AI_Ship_thumbnail.png" where the identifier
        # identifies this specific livery, but not the same name for every one.
        marked_id = normalized_name("".join(w for w in re.findall(r"[a-z0-9]+", stem)
                                               if w not in PREVIEW_WORDS)) in ids
        if explicit and (generic or marked_id):
            rank = 0 if stem in PREVIEW_WORDS else 1
        elif identity and allow_identifier and p.suffix.casefold() != ".dds":
            rank = 2
        else:
            continue
        choices.append((rank, p.name.casefold(), p.name, p))
    for _, _, _, p in sorted(choices):
        try:
            with Image.open(p) as image:
                if image.format not in ("PNG", "JPEG", "BMP", "DDS") or GENERATED_THUMBNAIL_TAG in image.info:
                    continue
                image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            continue
        return p.resolve()
    return None


def assign_previews(rows, exts):
    """Choose livery-local images first, then unambiguous shared-folder images."""
    refs = {model: model_texture_stems(model) for model in {v.model for v in rows}}
    folder_counts = Counter(v.texture for v in rows)
    model_counts = Counter(v.model.parent for v in rows)
    identifiers = {}
    for v in rows:
        names = [v.name, suffix(v.texture.name)]
        # Family/model names cannot identify a particular repaint when shared.
        if len(rows) == 1:
            names.extend((v.family.name, v.model.stem))
        elif sum(other.model == v.model for other in rows) == 1:
            names.append(v.model.stem)
        identifiers[v.key] = {normalized_name(n) for n in names if normalized_name(n)}
    counts = Counter(n for names in identifiers.values() for n in names)
    family_refs = set().union(*(r or set() for r in refs.values()))
    result = []
    for v in rows:
        names = {n for n in identifiers[v.key] if counts[n] == 1}
        texture_refs = refs[v.model]
        # A texture folder may contain extra, unused atlases. Never accept an
        # arbitrary file simply because it isn't named in the model.
        image = choose_image(v.texture, exts, texture_refs,
                             identifiers=names, generic=folder_counts[v.texture] == 1,
                             allow_identifier=texture_refs is not None)
        if image is None:
            image = choose_image(v.family, exts, family_refs, identifiers=names,
                                 generic=len(rows) == 1, allow_identifier=True)
        if image is None and v.model.parent not in (v.family, v.texture):
            image = choose_image(v.model.parent, exts, texture_refs, identifiers=names,
                                 generic=model_counts[v.model.parent] == 1,
                                 allow_identifier=texture_refs is not None)
        result.append(replace(v, thumbnail=image))
    return result


def resolve_family(family, exts=(".png", ".jpg", ".jpeg", ".bmp", ".dds"), skip_lm=True):
    """Return (valid unique model/texture pairs, diagnostic messages)."""
    family = Path(family).resolve()
    entries = children(family)
    models = [p for p in entries if p.is_dir() and is_variant(p.name, "model")]
    textures = [p for p in entries if p.is_dir() and
                (is_variant(p.name, "texture") or p.name.casefold() == "textures")]
    direct = any(p.is_file() and p.suffix.casefold() == ".mdl" for p in entries)
    rows, warnings, seen = [], [], set()

    def add(model_dir, texture_dir, title):
        model = resolve_model(model_dir)
        texture = texture_dir.resolve()
        key = str(model), str(texture)
        if key not in seen:
            rows.append(Vessel(family, model, texture, title))
            seen.add(key)

    def finish():
        return assign_previews(rows, exts), warnings


    def find_variant(prefix, variant):
        return named(family, prefix + ("." + variant if variant else ""), directory=True)

    # sim.cfg is the standard FSX boat variant list. Other recognised config
    # names are only used if they actually have [fltsim.N] entries.
    configs = []
    for filename in ("sim.cfg", "boat.cfg", "aircraft.cfg"):
        cfg = named(family, filename)
        if cfg:
            sections = read_cfg(cfg)
            variants = [(k, v) for k, v in sections.items() if re.fullmatch(r"fltsim\.\d+", k)]
            if variants:
                configs.append((cfg, sorted(variants, key=lambda kv: int(kv[0].split(".")[1]))))
    if configs:
        if len(configs) > 1:
            warnings.append(f"{family}: multiple variant configs; using {configs[0][0].name}")
        cfg, variants = configs[0]
        for section, values in variants:
            try:
                m = safe_name(values.get("model", ""))
                t = safe_name(values.get("texture", ""))
                md = find_variant("model", m)
                if md is None and not m and direct:
                    md = family
                td = find_variant("texture", t)
                if td is None and not t:
                    td = named(family, "textures", directory=True)
                    if td is None and not textures:
                        td = md
                if md is None or td is None:
                    raise ValueError(f"missing model={m or '(default)'} or texture={t or '(default)'}")
                title = values.get("title") or td.name
                add(md, td, title)
            except (OSError, ValueError) as exc:
                warnings.append(f"{cfg} [{section}]: {exc}")
        return finish()

    # Config-free packages: exact suffix pairs first. A single unnumbered
    # model (or direct MDL) can supply several texture variants.
    base = find_variant("model", "")
    for td in textures:
        try:
            t = suffix(td.name)
            md = find_variant("model", t)
            if md is None and t and len(models) == 1 and base is not None:
                md = base
            if md is None and direct and not models:
                md = family
            if md is None:
                raise ValueError("no unambiguous matching model directory")
            add(md, td, td.name)
        except (OSError, ValueError) as exc:
            warnings.append(f"{td}: {exc}")
    if not textures:
        for md in models or ([family] if direct else []):
            try:
                add(md, md, md.name if md != family else family.name)
            except (OSError, ValueError) as exc:
                warnings.append(f"{md}: {exc}")
    return finish()


def discover(folders, exts=(".png", ".jpg", ".jpeg", ".bmp", ".dds"), skip_lm=True,
             cancelled=lambda: False):
    """Scan family roots once; overlapping library folders are deduplicated."""
    families, warnings = set(), []
    for folder in folders:
        root = Path(folder).expanduser()
        if is_variant(root.name, "model") or is_variant(root.name, "texture"):
            root = root.parent
        if not root.is_dir():
            warnings.append(f"Folder not available: {root}")
            continue
        for parent, dirs, files in os.walk(root, onerror=lambda exc: warnings.append(str(exc))):
            if cancelled():
                return [], []
            p = Path(parent)
            if any(f.casefold().endswith(".mdl") for f in files):
                families.add((p.parent if is_variant(p.name, "model") else p).resolve())
    rows = []
    for family in sorted(families, key=lambda p: (str(p).casefold(), str(p))):
        if cancelled():
            return [], []
        try:
            found, issues = resolve_family(family, exts, skip_lm)
            rows.extend(found)
            warnings.extend(issues)
        except (OSError, ValueError) as exc:
            warnings.append(f"{family}: {exc}")
    unique = {v.key: v for v in rows}
    return sorted(unique.values(), key=lambda v: (v.label.casefold(), v.key)), warnings


# The original browser scans screenshot folders recursively. They are often
# separate from SimObjects/Boats and their image names do not have "thumbnail"
# in them. Keep that image catalogue independent of the resolved vessel rows.
from collections import defaultdict
import unicodedata

IMAGE_DIRECTORIES = frozenset(("images", "image", "screenshots", "screenshot",
                               "previews", "preview", "thumbnails", "thumbnail"))


@dataclass(frozen=True)
class GalleryItem:
    thumbnail: Path | None
    candidates: tuple[Vessel, ...]
    preferred: Vessel | None = None

    @property
    def label(self):
        if self.thumbnail is not None:
            return f"{self.thumbnail.parent.name} / {self.thumbnail.stem}"
        if self.preferred is not None:
            return self.preferred.label
        return "Unresolved preview"

    @property
    def search_text(self):
        return " ".join([self.label, str(self.thumbnail or ""),
                         *(f"{v.label} {v.model} {v.texture}" for v in self.candidates)])


def name_tokens(value):
    plain = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    words = re.findall(r"[a-z0-9]+", plain)
    if words and words[0] == "ai":
        words = words[1:]
    return words


def name_keys(value):
    """Exact separator-insensitive name, plus a simulator-suffix alias."""
    words = name_tokens(value)
    if not words:
        return "", ""
    base = list(words)
    if base[-1] in ("fsx", "p3d", "prepar3d"):
        base.pop()
    return "".join(words), "".join(base)


def screenshot_view_base(value):
    """Recognise common numbered screenshot views only as family suggestions."""
    words = name_tokens(value)
    if not words:
        return ""
    if len(words) > 1 and words[-1] in tuple(str(i) for i in range(1, 10)):
        words.pop()
        if words and words[-1] in ("fsx", "p3d", "prepar3d"):
            words.pop()
        return "".join(words)
    return ""


def scan_images(folders, exts, skip_lm=True, cancelled=lambda: False, vessels=()):
    """Recursively scan screenshot collections and resolved vessel packages.

    Dedicated Images folders are trusted as screenshot collections. Arbitrary
    filenames within vessel packages must be distinguishable from textures.
    """
    allowed = PREVIEW_EXTS.intersection(s.casefold() for s in exts)
    found = set()
    issues = []
    family_refs = defaultdict(set)
    parsed = defaultdict(bool)
    cache = {}
    for vessel in vessels:
        if vessel.model not in cache:
            cache[vessel.model] = model_texture_stems(vessel.model)
        refs = cache[vessel.model]
        family_refs[vessel.family].update(refs or ())
        parsed[vessel.family] = parsed[vessel.family] or refs is not None

    def texture_tree(path):
        return any(is_variant(part, "texture") or part.casefold() == "textures"
                   for part in path.parts)

    def power_of_two(n):
        return n > 0 and n & (n-1) == 0

    for folder in folders:
        root = Path(folder).expanduser()
        if not root.is_dir():
            continue  # reported by model scan
        for parent, dirs, files in os.walk(root, onerror=lambda e: issues.append(str(e))):
            if cancelled():
                return [], []
            p = Path(parent)
            real = p.resolve()
            owner = next((d for d in (real, *real.parents) if d in family_refs), None)
            in_texture = texture_tree(p)
            dedicated = any(part.casefold() in IMAGE_DIRECTORIES for part in p.parts) and not in_texture
            if not dedicated and owner is None:
                continue
            for filename in files:
                if cancelled():
                    return [], []
                image = p / filename
                if image.suffix.casefold() not in allowed or image.name.casefold().startswith(GENERATED_THUMBNAIL_PREFIX.casefold()):
                    continue
                stem = image.stem.casefold()
                words = set(re.findall(r"[a-z0-9]+", stem))
                explicit = bool(words.intersection(PREVIEW_WORDS))
                if skip_lm and stem.endswith("_lm"):
                    continue
                if image.suffix.casefold() == ".dds" and not explicit:
                    continue
                if not dedicated:
                    if stem in family_refs[owner] or words.intersection(TEXTURE_WORDS):
                        continue
                resolved = image.resolve()
                if resolved in found:
                    continue
                # Avoid a linked screenshot which is actually stored as a
                # texture, and don't read outside the selected library tree.
                if not resolved.is_relative_to(real) or (not in_texture and texture_tree(resolved)):
                    continue
                try:
                    with Image.open(resolved) as im:
                        if im.format not in ("PNG", "JPEG", "BMP", "DDS") or GENERATED_THUMBNAIL_TAG in im.info:
                            continue
                        w, h = im.size
                        # FSX material maps are usually power-of-two images.
                        # For arbitrary in-package names (pati6ve4, etc.) require
                        # screenshot-like dimensions, in addition to the MDL
                        # texture reference and suffix checks. In texture trees
                        # do not guess PNG/BMP screenshots when TEXT is unreadable.
                        if not dedicated and not explicit:
                            looks_like_capture = (w >= 250 and h >= 140 and
                                                  1.12 <= w / h <= 3.2 and
                                                  not (power_of_two(w) and power_of_two(h)))
                            # Arbitrarily named JPEGs in the vessel package
                            # root are commonly supplied screenshots (e.g.
                            # AI_A14_PATINO/pati6ve4.jpg).
                            known_photo_location = real == owner and not in_texture and im.format == "JPEG"
                            if not looks_like_capture and not known_photo_location:
                                continue
                            if in_texture and not parsed[owner] and im.format != "JPEG":
                                continue
                        im.verify()
                except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                    continue
                found.add(resolved)
    return sorted(found, key=lambda p: (str(p).casefold(), str(p))), issues


def match_gallery_images(images, vessels, cancelled=lambda: False):
    """Associate images with exact names; ambiguous names stay user-selectable."""
    family_rows = defaultdict(list)
    exact = defaultdict(dict)
    aliases = defaultdict(dict)
    direct = defaultdict(list)

    for v in vessels:
        family_rows[v.family].append(v)
        if v.thumbnail:
            direct[v.thumbnail].append(v)
        # Include meaningful names from all three FSX sources. A repaint
        # suffix is only meaningful with a family or model name attached.
        names = {v.family.name, v.model.stem, v.name}
        variant = suffix(v.texture.name)
        if variant:
            names.update((v.family.name + " " + variant, v.model.stem + " " + variant))
        for name in names:
            key, alias = name_keys(name)
            if key and key not in ("model", "texture", "textures"):
                exact[key][v.key] = v
                aliases[key][v.key] = v
            if alias and alias not in ("model", "texture", "textures"):
                aliases[alias][v.key] = v

    gallery = []
    assigned = {}
    represented = set()
    for image in images:
        if cancelled():
            return [], []
        # Local resolver already knows the exact image-to-livery relationship.
        candidates = list(direct.get(image, ()))
        preferred = None
        if candidates:
            if len(candidates) == 1:
                preferred = candidates[0]
        else:
            # Scope a nested Images folder to its own vessel's family first.
            owner = next((parent for parent in image.parents if parent in family_rows), None)
            key, alias = name_keys(image.stem)
            pool = list(exact.get(key, {}).values())
            if owner is not None:
                pool = [v for v in pool if v.family == owner]
            if not pool:
                pool = list(aliases.get(alias, {}).values())
                if owner is not None:
                    pool = [v for v in pool if v.family == owner]
            if pool:
                candidates = pool
                if len(candidates) == 1:
                    preferred = candidates[0]
            else:
                # A numbered screen capture may depict a family without
                # identifying a specific livery. Never preselect from this alias.
                base = screenshot_view_base(image.stem)
                pool = list(aliases.get(base, {}).values()) if base else []
                if owner is not None:
                    pool = [v for v in pool if v.family == owner]
                    if not pool:
                        pool = family_rows[owner]
                candidates = pool
                if owner is not None and len(candidates) == 1:
                    preferred = candidates[0]
        if preferred is not None:
            assigned.setdefault(preferred.key, image)
        represented.update(v.key for v in candidates)
        gallery.append(GalleryItem(image, tuple(candidates), preferred))

    # Unique matches may supply the per-livery preview in the selection window.
    # Do not use a shared family image as if it represents all repaints.
    updated = {v.key: replace(v, thumbnail=v.thumbnail or assigned.get(v.key)) for v in vessels}
    gallery = [GalleryItem(g.thumbnail, tuple(updated[v.key] for v in g.candidates),
                           updated[g.preferred.key] if g.preferred else None) for g in gallery]
    gallery.sort(key=lambda g: (str(g.thumbnail).casefold(), str(g.thumbnail)))
    # The image gallery is displayed first; optional no-preview entries remain
    # available for all independently resolved models and liveries.
    for v in updated.values():
        if v.key not in represented:
            gallery.append(GalleryItem(None, (v,), v))
    return gallery, list(updated.values())


def discover_gallery(folders, exts=(".png",), skip_lm=True, cancelled=lambda: False):
    vessels, issues = discover(folders, exts, skip_lm, cancelled)
    if cancelled():
        return [], [], []
    images, image_issues = scan_images(folders, exts, skip_lm, cancelled, vessels)
    if cancelled():
        return [], [], []
    # Retain any conservative in-package thumbnail matches as well as the
    # external Images catalogue. Deduplicate overlapping scan roots.
    images = sorted(set(images).union(v.thumbnail for v in vessels if v.thumbnail),
                    key=lambda p: (str(p).casefold(), str(p)))
    gallery, vessels = match_gallery_images(images, vessels, cancelled)
    return gallery, vessels, issues + image_issues

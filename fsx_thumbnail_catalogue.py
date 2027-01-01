"""Model-first FSX catalogue: self-contained, exact livery thumbnails in vessel roots."""
from dataclasses import dataclass, replace
from pathlib import Path
import hashlib
import errno
import shutil
import json
import os
import re
import tempfile

from PIL import Image, PngImagePlugin
from fsx_image_associations import file_stamp, image_digest, TEXTURE_EXTENSIONS, AssociationStore
from fsx_vessel_resolver import (Vessel, discover_gallery, resolve_family,
                                 is_variant, GENERATED_THUMBNAIL_PREFIX, GENERATED_THUMBNAIL_TAG)

TAG = GENERATED_THUMBNAIL_TAG
PREFIX = GENERATED_THUMBNAIL_PREFIX
VERSION = 2
CONFIG = Path.home() / ".ai_ship_browser.json"


def managed_name(path):
    return (path.suffix.casefold() == ".png" and
            path.name.casefold().startswith(PREFIX.casefold()))


def managed_image(path):
    """Only the reserved namespace plus metadata identifies our generated images."""
    if not managed_name(path):
        return False
    try:
        with Image.open(path) as im:
            return im.format == "PNG" and TAG in im.info
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def texture_files(folder):
    # Direct material lookup is unchanged. In flat FSX layouts a generated
    # preview lives beside textures; it must not invalidate its own fingerprint.
    return [p for p in sorted(folder.iterdir(), key=lambda q: (q.name.casefold(), q.name))
            if (p.suffix.casefold() in TEXTURE_EXTENSIONS or p.name.casefold() == "texture.cfg")
            and p.is_file() and not managed_image(p)]


def identity(vessel):
    """Fast source signature used during conversion and on ordinary rescans."""
    folder = Path(vessel.texture)
    st = folder.stat()
    files = [[p.name, file_stamp(p)] for p in texture_files(folder)]
    data = json.dumps([[st.st_dev, st.st_ino], files], ensure_ascii=True, separators=(",", ":"))
    return {"model_stamp": file_stamp(vessel.model),
            "texture_manifest": hashlib.sha256(data.encode("utf-8")).hexdigest()}


def portable_identity(vessel):
    """Content fingerprints verify a whole copied/moved FSX vessel package."""
    before = identity(vessel)
    result = {"model_sha256": image_digest(vessel.model),
              "textures": [[p.name, image_digest(p)] for p in texture_files(vessel.texture)]}
    if identity(vessel) != before:
        raise ValueError("Source files changed during content verification")
    return result


def normalize_scan_root(folder):
    p = Path(folder).expanduser().resolve()
    return p.parent if is_variant(p.name, "model") or is_variant(p.name, "texture") else p


def register_scan_family(family, config=None):
    """A manually converted family remains findable even outside saved roots.

    This stores a folder path only in the browser's existing configuration;
    all images and exact association records stay in the FSX package.
    """
    path = Path(config if config is not None else CONFIG)
    family = Path(family).resolve()
    try:
        folders = json.loads(path.read_text())
    except FileNotFoundError:
        folders = []
    if not isinstance(folders, list) or not all(isinstance(p, str) for p in folders):
        raise ValueError("Existing scan-folder settings are invalid; add the vessel folder manually")
    if any(family.is_relative_to(normalize_scan_root(p)) for p in folders):
        return False
    folders.append(str(family))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".scan-folders-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(folders, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return True


def exact_vessel(model, texture):
    model, texture = Path(model).resolve(), Path(texture).resolve()
    family = model.parent.parent if is_variant(model.parent.name, "model") else model.parent
    try:
        rows, _ = resolve_family(family, ())
        for v in rows:
            if v.key == (str(model), str(texture)):
                return v
    except (OSError, ValueError):
        pass
    return Vessel(family, model, texture, f"{model.stem} / {texture.name}")


def replayable_vessel(model, sources, find_texture):
    """Only cache a conversion reproduced by a single exact texture directory."""
    if not sources:
        raise ValueError("No source textures identified")
    files = {name: Path(path).resolve() for name, path in sources.items()}
    folders = {p.parent for p in files.values()}
    if len(folders) != 1:
        raise ValueError("Textures came from multiple folders; no single reproducible livery")
    folder = next(iter(folders))
    for name, path in files.items():
        selected = find_texture(folder, name)
        if not selected or Path(selected).resolve() != path:
            raise ValueError("Individual texture override cannot be reproduced from one folder")
    if len({p.stem.casefold() for p in files.values()}) != len(set(files.values())):
        raise ValueError("Multiple source textures share a conversion output name")
    return exact_vessel(model, folder)


@dataclass(frozen=True)
class CatalogueItem:
    vessel: Vessel
    source: str
    @property
    def thumbnail(self):
        return self.vessel.thumbnail
    @property
    def label(self):
        return self.vessel.label
    @property
    def search_text(self):
        v = self.vessel
        return f"{v.label} {v.model} {v.texture}"
    @property
    def candidates(self):
        return (self.vessel,)
    @property
    def preferred(self):
        return self.vessel


class ThumbnailStore:
    """No central image cache: every PNG is saved in the FSX vessel root."""

    @staticmethod
    def relative_paths(vessel):
        family = Path(vessel.family).resolve()
        try:
            model = Path(vessel.model).resolve().relative_to(family)
            texture = Path(vessel.texture).resolve().relative_to(family)
        except ValueError as exc:
            raise ValueError("Model and texture folder must be within the same FSX vessel folder") from exc
        return family, model, texture

    def path(self, vessel):
        family, model, texture = self.relative_paths(vessel)
        key = "\0".join((model.as_posix(), texture.as_posix()))
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        def slug(name):
            return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_-")[:64] or "vessel"
        readable = f"{slug(model.stem)}_{slug(texture.name or 'flat')}"
        return family / f"{PREFIX}{readable}_{digest}_thumbnail.png"

    def _record(self, path):
        """Only a managed PNG with an exact, contained model/livery pair qualifies."""
        path = Path(path)
        if not managed_name(path) or path.is_symlink():
            return None
        try:
            with Image.open(path) as im:
                record = json.loads(im.info[TAG])
                if im.format != "PNG" or record["version"] != VERSION:
                    return None
                family = path.parent.resolve()
                model, texture = Path(record["model"]), Path(record["texture"])
                if (model.is_absolute() or texture.is_absolute() or
                    ".." in model.parts or ".." in texture.parts or
                    not isinstance(record["name"], str) or
                    not isinstance(record["flip"], bool) or type(record["lod"]) is not int):
                    return None
                v = Vessel(family, (family/model).resolve(), (family/texture).resolve(), record["name"])
                if self.path(v) != path.resolve() or not v.model.is_file() or not v.texture.is_dir():
                    return None
                return v, record
        except (OSError, ValueError, KeyError, TypeError, SyntaxError, Image.DecompressionBombError):
            return None

    def read(self, path):
        """Verify the exact associated assets, including after a whole-folder copy."""
        data = self._record(path)
        if not data:
            return None
        v, record = data
        try:
            valid = (record["identity"] == identity(v) or
                     record["portable_identity"] == portable_identity(v))
            if valid:
                with Image.open(path) as im:
                    im.verify()
            return v, record, valid
        except (OSError, ValueError, KeyError, TypeError, SyntaxError, Image.DecompressionBombError):
            return v, record, False

    def lookup(self, vessel):
        try:
            path = self.path(vessel)
        except ValueError:
            return None
        data = self.read(path)
        return path if data and data[0].key == vessel.key and data[2] else None

    def recipe(self, vessel):
        try:
            data = self.read(self.path(vessel))
        except ValueError:
            return None
        return (data[1]["flip"], data[1]["lod"]) if data and data[0].key == vessel.key and data[2] else None

    def registered(self, folders, cancelled=lambda: False):
        """Find self-contained records, including manually converted models."""
        seen = set()
        for folder in folders:
            root = normalize_scan_root(folder)
            if not root.is_dir():
                continue
            for directory, _, files in os.walk(root):
                if cancelled():
                    return
                for name in files:
                    path = Path(directory) / name
                    if not managed_name(path) or path.is_symlink():
                        continue
                    path = path.resolve()
                    if path in seen:
                        continue
                    seen.add(path)
                    data = self.read(path)
                    if data:
                        yield data[0], path if data[2] else None

    def save(self, vessel, image, expected, flip, lod):
        path = self.path(vessel)
        if expected != identity(vessel):
            raise ValueError("Source model or textures changed during thumbnail generation")
        portable = portable_identity(vessel)
        if expected != identity(vessel):
            raise ValueError("Source files changed during thumbnail verification")
        existing = None
        if path.exists() or path.is_symlink():
            record = self._record(path)
            if not record or record[0].key != vessel.key:
                raise FileExistsError(f"Existing file is not this vessel's generated thumbnail: {path}")
            existing = file_stamp(path)
        _, model, texture = self.relative_paths(vessel)
        meta = PngImagePlugin.PngInfo()
        meta.add_text(TAG, json.dumps({"version": VERSION, "model": model.as_posix(),
            "texture": texture.as_posix(), "name": vessel.name, "identity": expected,
            "portable_identity": portable, "flip": bool(flip), "lod": int(lod)}, ensure_ascii=True))
        fd, tmp = tempfile.mkstemp(prefix=".xp-ship-thumbnail-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                image.save(stream, format="PNG", pnginfo=meta)
                stream.flush()
                os.fsync(stream.fileno())
            if expected != identity(vessel):
                raise ValueError("Source files changed while saving thumbnail")
            if existing is None:
                # No-overwrite atomic publication. Never replace user artwork.
                try:
                    os.link(tmp, path)
                except OSError as exc:
                    if exc.errno not in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EXDEV):
                        raise
                    # Some removable/network filesystems lack hard links.
                    # Exclusive creation still cannot overwrite any user file.
                    with open(path, "xb") as target:
                        try:
                            with open(tmp, "rb") as source:
                                shutil.copyfileobj(source, target)
                            target.flush()
                            os.fsync(target.fileno())
                        except Exception:
                            path.unlink(missing_ok=True)
                            raise
            else:
                if path.is_symlink() or file_stamp(path) != existing:
                    raise FileExistsError(f"Thumbnail changed while saving: {path}")
                os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return path


def discover_catalogue(folders, exts, skip_lm, store, associations, cancelled=lambda: False):
    """One entry per exact pair. External images require a prior confirmed link."""
    gallery, vessels, issues = discover_gallery(folders, exts, skip_lm, cancelled)
    if cancelled():
        return [], [], []
    # Remove the legacy gallery's speculative external preview assignments.
    rows = {v.key: replace(v, thumbnail=None) for v in vessels}
    local, confirmed = {}, {}
    texture_roots = {v.texture for v in vessels}
    model_roots = {v.model.parent for v in vessels if is_variant(v.model.parent.name, "model")}
    associations.reload()
    if associations.error:
        issues.append(associations.error)
    for item in gallery:
        if cancelled():
            return [], [], []
        p = item.thumbnail
        if p is None:
            continue
        if item.preferred and len(item.candidates) == 1 and p.is_relative_to(item.preferred.family):
            v = item.preferred
            # A screenshot within another repaint's folder cannot identify this one.
            owner_tex = next((q for q in p.parents if q in texture_roots), None)
            owner_model = next((q for q in p.parents if q in model_roots), None)
            if ((owner_tex is None or owner_tex == v.texture) and
                    (owner_model is None or owner_model == v.model.parent)):
                local.setdefault(v.key, p)
        if str(p) in associations.records:
            link = associations.resolve(p, vessels)
            if link.status == "confirmed":
                confirmed.setdefault(link.vessel.key, p)
    generated = {}
    for v, path in store.registered(folders, cancelled):
        if cancelled():
            return [], [], []
        rows.setdefault(v.key, v)
        if path and ".png" in exts:
            generated[v.key] = path
    items = []
    for key, v in rows.items():
        path = generated.get(key) or confirmed.get(key) or local.get(key)
        source = ("Generated thumbnail" if key in generated else
                  "Confirmed photograph" if key in confirmed else
                  "In-package preview" if path else "No thumbnail")
        items.append(CatalogueItem(replace(v, thumbnail=path), source))
    items.sort(key=lambda g: (g.thumbnail is None, g.label.casefold(), g.vessel.key))
    return items, [g.vessel for g in items], issues

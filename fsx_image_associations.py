"""Persistent, explicit screenshot-to-MDL-and-livery links for XP Ship Studio.

Filename suggestions are never written here automatically. Canonical paths and
asset metadata are checked against the current model catalogue before reuse.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
import tempfile

from fsx_vessel_resolver import Vessel

VERSION = 1
TEXTURE_EXTENSIONS = {".dds", ".png", ".bmp", ".jpg", ".jpeg", ".tga", ".tif", ".tiff"}


@dataclass(frozen=True)
class LinkState:
    status: str  # unconfirmed, confirmed, stale, outside_scan
    vessel: Vessel | None = None
    reason: str = ""


def absolute(path):
    return str(Path(path).expanduser().resolve())


def file_stamp(path):
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    s = p.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino]


def image_digest(path):
    """The same filename must not silently stand for a different photograph."""
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def texture_manifest(folder):
    """Fingerprint the direct material files used by the existing converter.

    Names, file sizes, timestamps and filesystem identity detect ordinary
    replacement or edits without re-reading large texture sets on every scan.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise FileNotFoundError(str(folder))
    s = folder.stat()
    files = []
    for p in sorted(folder.iterdir(), key=lambda q: (q.name.casefold(), q.name)):
        if (p.suffix.casefold() in TEXTURE_EXTENSIONS or p.name.casefold() == "texture.cfg") and p.is_file():
            files.append([p.name, file_stamp(p)])
    data = json.dumps([[s.st_dev, s.st_ino], files], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def asset_identity(image, vessel):
    return {
        "image_sha256": image_digest(image),
        "model_stamp": file_stamp(vessel.model),
        "texture_manifest": texture_manifest(vessel.texture),
    }


class AssociationStore:
    def __init__(self, path):
        self.path = Path(path)
        self.records = {}
        self.error = ""
        self.reload()

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if (not isinstance(data, dict) or data.get("version") != VERSION or
                not isinstance(data.get("associations"), dict)):
            raise ValueError("Unsupported image association file format")
        records = data["associations"]
        required = {"model", "texture", "family", "name",
                    "image_sha256", "model_stamp", "texture_manifest"}
        for key, value in records.items():
            if (not isinstance(key, str) or not Path(key).is_absolute()
                    or not isinstance(value, dict) or not required.issubset(value)
                    or not all(isinstance(value[field], str) for field in
                               ("model", "texture", "family", "name", "image_sha256", "texture_manifest"))
                    or not all(Path(value[field]).is_absolute() for field in ("model", "texture", "family"))
                    or not isinstance(value["model_stamp"], list)
                    or len(value["model_stamp"]) != 5
                    or not all(isinstance(x, int) for x in value["model_stamp"])):
                raise ValueError("Malformed image association record")
        return records

    def reload(self):
        try:
            self.records = self._read()
            self.error = ""
        except (OSError, ValueError) as exc:
            self.records = {}
            self.error = f"Cannot read {self.path}: {exc}. Existing file has not been changed."

    def _save(self, records):
        """Replace only after a complete successful write; preserve corrupt files."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"version": VERSION, "associations": records},
                          stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self.records = records
        self.error = ""

    def confirm(self, image, vessel):
        """Called only after explicit user confirmation of exactly one livery."""
        records = self._read()  # refuse to overwrite malformed/unsupported data
        key = absolute(image)
        record = {
            "model": absolute(vessel.model),
            "texture": absolute(vessel.texture),
            "family": absolute(vessel.family),
            "name": vessel.name,
            **asset_identity(key, vessel),
        }
        records[key] = record
        self._save(records)

    def forget(self, image):
        records = self._read()
        key = absolute(image)
        if key in records:
            del records[key]
            self._save(records)
        else:
            self.records = records

    def resolve(self, image, catalogue):
        """Resolve only a saved exact path pair still present in this scan."""
        if image is None:
            return LinkState("unconfirmed")
        if self.error:
            return LinkState("unconfirmed", reason=self.error)
        key = absolute(image)
        record = self.records.get(key)
        if record is None:
            return LinkState("unconfirmed")
        vessel = next((v for v in catalogue if v.key == (record["model"], record["texture"])
                       and str(v.family) == record["family"]), None)
        if vessel is None:
            return LinkState("outside_scan", reason="Saved model/livery is not in the active scan. Add its library folder or explicitly choose a new match.")
        try:
            current = asset_identity(key, vessel)
        except (OSError, ValueError) as exc:
            return LinkState("stale", vessel, f"Saved match cannot be read: {exc}")
        if any(record[k] != value for k, value in current.items()):
            return LinkState("stale", vessel, "Image, model or livery files changed. Confirm the exact match again.")
        return LinkState("confirmed", vessel)

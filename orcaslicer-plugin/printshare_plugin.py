# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "PrintShare"
# description = "Shares what you're printing to your private PrintShare feed."
# author = "PrintShare"
# version = "2.0.0"
# type = "script"
# ///
"""PrintShare -- native OrcaSlicer 2.6+ plugin and standalone uploader.

In OrcaSlicer it adds two capabilities:

  * PrintShare Auto-Share: listens for prints being sent or finishing, and posts them.
  * Share Current Print to PrintShare: posts the current plate on demand.

How a sent print is matched to its files: OrcaSlicer slices each plate to a temporary
``.<pid>.<n>.gcode`` (GCodeExportFinished reports that path). Sending a print writes the
matching ``.<pid>.<n>.3mf`` beside it, with the plate picture and slice stats, just before
PrintJobStarted fires. That .3mf is what gets read; the G-code is the fallback.

How a finished print is recognised: PrintStateChanged carries only a printer's device id and its
new status, so it is matched to the last job this OrcaSlicer session sent to that printer.

Everything slow (parsing, uploading) happens on a background thread, and every failure is
logged and swallowed, so a print send is never delayed or broken by this plugin.

Command line:
    python3 printshare_plugin.py --token ing_... plate.gcode.3mf
    python3 printshare_plugin.py --token ing_... --test-connection
    python3 printshare_plugin.py --dry-run plate.gcode.3mf
"""

from __future__ import annotations

import base64
import binascii
import csv
from dataclasses import dataclass, field, replace
import hashlib
import html
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

VERSION = "2.0.0"
CAP_AUTO_NAME = "PrintShare Auto-Share"
CAP_MANUAL_NAME = "Share Current Print to PrintShare"

TRIGGER_MODES = ("on_upload_done", "on_send", "on_print_complete", "on_export", "manual_only")
TRIGGER_ALIASES = {"on_finish": "on_upload_done"}  # the name used before version 2
DEFAULT_SERVER = "https://api.printshare.app"
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "server_url": DEFAULT_SERVER,
    "allow_insecure_http": False,
    "ingest_token": "",
    "trigger_mode": "on_upload_done",
    "caption_template": "Just sent to {printer}!",
    "include_plate_preview": True,
    "dry_run": False,
}

# "Just sent" would be wrong hours later, so this replaces the default caption, and only that one.
PRINT_COMPLETE_CAPTION = "Just finished on {printer}!"

# Printer statuses, as reported by Bambu printers and by OrcaSlicer's other printer agents.
ACTIVE_STATUSES = {"PREPARE", "SLICING", "RUNNING", "PRINTING", "PAUSE", "PAUSED"}
PRINTING_STATUSES = {"RUNNING", "PRINTING"}
FINISHED_STATUSES = {"FINISH", "FINISHED", "COMPLETE", "COMPLETED"}
FAILED_STATUSES = {"FAILED", "ERROR", "CANCELLED", "CANCELED"}

DEDUPE_WINDOW_SECONDS = 300
FRESH_3MF_SECONDS = 15 * 60
HTTP_TIMEOUT_SECONDS = 20
RETRY_DELAYS_SECONDS = (2, 8)
PERMISSION_RETRY_SECONDS = 30

MAX_TITLE = 140
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_CONFIG_BYTES = 16 * 1024 * 1024
GCODE_SCAN_BYTES = 1024 * 1024
MAX_LOG_BYTES = 256 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PRINT_SUFFIXES = (".3mf", ".gcode", ".gco", ".bgcode")
# The token never leaves this computer on the way to these, so plain http is fine for them.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
INSECURE_HTTP_ENV = "PRINTSHARE_ALLOW_INSECURE_HTTP"


class ShareError(Exception):
    """A share that could not be completed; the message is written for the user."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    enabled: bool = True
    server_url: str = DEFAULT_SERVER
    allow_insecure_http: bool = False
    ingest_token: str = field(default="", repr=False)
    trigger_mode: str = DEFAULTS["trigger_mode"]
    caption_template: str = DEFAULTS["caption_template"]
    include_plate_preview: bool = True
    dry_run: bool = False

    @classmethod
    def from_mapping(cls, raw: Any) -> "Config":
        src = {**DEFAULTS, **(raw if isinstance(raw, Mapping) else {})}

        def flag(key: str) -> bool:
            value = src[key]
            if isinstance(value, str):
                text = value.strip().lower()
                if text in ("1", "true", "yes", "on"):
                    return True
                if text in ("0", "false", "no", "off"):
                    return False
                return DEFAULTS[key]
            return bool(value)

        def text(key: str) -> str:
            value = src[key]
            return value.strip() if isinstance(value, str) else DEFAULTS[key]

        mode = text("trigger_mode")
        mode = TRIGGER_ALIASES.get(mode, mode)
        server_url = text("server_url") or DEFAULT_SERVER
        ingest_token, pasted_server = split_token(text("ingest_token"))
        if pasted_server and server_url.rstrip("/") == DEFAULT_SERVER:
            server_url = pasted_server
        # A webhook URL pasted as the server would carry its token into messages and the log.
        if re.search(r"[?#]", server_url):
            misplaced_token, own_server = split_token(server_url)
            server_url = own_server or re.split(r"[?#]", server_url)[0]
            ingest_token = ingest_token or (misplaced_token if own_server else "")
        return cls(
            enabled=flag("enabled"),
            server_url=server_url,
            allow_insecure_http=flag("allow_insecure_http") or os.environ.get(INSECURE_HTTP_ENV, "").strip().lower() in ("1", "true"),
            ingest_token=ingest_token,
            # An unreadable mode must not start posting on its own.
            trigger_mode=mode if mode in TRIGGER_MODES else "manual_only",
            caption_template=text("caption_template"),
            include_plate_preview=flag("include_plate_preview"),
            dry_run=flag("dry_run"),
        )


def split_token(text: str) -> tuple[str, str | None]:
    """The token, and the server if there is one, in whatever was pasted as the ingest token.

    PrintShare shows the token as part of a webhook URL, so people paste all of
    'https://host/v1/ingest/webhook?token=ing_...'. The settings page does the same in JavaScript.
    """
    text = text.strip().strip("\"'")
    token = re.search(r"(?:^|[?&])token=([^&#\s]+)", text)
    if not token:
        return text, None
    server = re.match(r"(https?://[^\s?#]+?)/v1/", text, re.I)
    return urllib.parse.unquote(token[1]), server[1] if server else None


def check_token(token: str) -> None:
    if not token:
        raise ShareError("Add your ingest token first (PrintShare > Profile > Connect Printer).")
    if "://" in token:
        raise ShareError("That web address has no ingest token in it. Copy the token that starts with ing_.")
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise ShareError("The ingest token has characters that don't belong in it. Copy it again.")


def api_url(server_url: str, path: str, allow_insecure_http: bool = False) -> str:
    """Join the server's address and an API path, accepting an address that already ends in /v1.

    The ingest token goes out with every request. So plain http is refused, unless the server is
    this computer or the user has allowed it.
    """
    base = server_url.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ShareError(f"The server address '{server_url}' must start with http:// or https://.")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS and not allow_insecure_http:
        raise ShareError(
            f"The server address '{server_url}' starts with http://, which would send your ingest token unencrypted. "
            'Use https://. For a server on your own network, turn on "Allow a server without https" in the '
            f"plugin's settings, or set {INSECURE_HTTP_ENV}=1 on the command line."
        )
    return base + path


_SECRETS = re.compile(r"(?i)(token=)[^&#\s\"']+|\bing_[\w-]+")


def redact(text: str) -> str:
    """Hide ingest tokens, wherever in a message they turn up."""
    return _SECRETS.sub(lambda match: (match[1] or "") + "[hidden]", text)


# ---------------------------------------------------------------------------
# Reading prints: .gcode.3mf, .3mf and .gcode
# ---------------------------------------------------------------------------


@dataclass
class PrintInfo:
    title: str | None = None
    printer: str | None = None
    filament: str | None = None
    weight_grams: float | None = None
    duration_seconds: int | None = None
    plate: int | None = None
    preview: bytes | None = field(default=None, repr=False)
    fingerprint: str | None = None  # identifies the sliced plate; see event_id()

    def filled_from(self, other: "PrintInfo") -> "PrintInfo":
        """A copy with this print's missing values taken from other."""
        gaps = {k: v for k, v in vars(other).items() if getattr(self, k) is None}
        return replace(self, **gaps)


def clean_title(name: str | None) -> str | None:
    """'desk_tray.gcode.3mf' -> 'desk tray'; a name that already has spaces keeps its underscores."""
    text = re.sub(r"(\.(gcode|gco|bgcode|3mf|stl|step|stp|obj))+$", "", (name or "").strip(), flags=re.I)
    if " " not in text:
        text = text.replace("_", " ")
    return " ".join(text.split())[:MAX_TITLE] or None


def filament_label(names: Sequence[str]) -> str | None:
    """'Bambu PLA Matte @BBL H2C', 'Generic PETG' -> 'Bambu PLA Matte + Generic PETG'."""
    # Presets from an imported bundle are named "_local/<bundle>/<name>".
    unbundled = (re.sub(r"^_(local|subscribed)/[^/]+/", "", name) for name in names if name)
    cleaned = (name.split("@")[0].strip() for name in unbundled)
    return " + ".join(dict.fromkeys(name for name in cleaned if name))[:300] or None


def _number(text: Any) -> float | None:
    try:
        value = float(str(text).strip())
    except ValueError:
        return None
    return value if 0 < value < 1_000_000 else None


def _split_list(value: str) -> list[str]:
    """Split a serialized slicer list: 'PLA;PETG' or '"Generic PLA";"Generic PETG"'."""
    if not value:
        return []
    return [item.strip() for item in next(csv.reader([value], delimiter=";"), [])]


def _sum_list(value: str) -> tuple[float | None, list[float]]:
    try:
        weights = [float(part) for part in re.split(r"[,;]", value) if part.strip()]
    except ValueError:
        return None, []
    return _number(round(sum(weights), 2)), weights


def _pick(names: Sequence[str], indexes: Sequence[int]) -> list[str]:
    return [names[i] for i in indexes if 0 <= i < len(names)]


def parse_duration(text: str) -> int | None:
    """'1d 2h 3m 4s' -> seconds."""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    parts = re.findall(r"(\d+)\s*([dhms])", text)
    return sum(int(n) * units[u] for n, u in parts) or None


_COMMENT = re.compile(r"^;\s*([^=:]+?)\s*[=:]\s*(.*?)\s*$")
_THUMBNAIL = re.compile(r"^; thumbnail(?:_PNG)? begin (\d+)x(\d+) \d+\s*$(.*?)^; thumbnail(?:_PNG)? end", re.M | re.S)


def parse_gcode_comments(text: str) -> PrintInfo:
    """Read the stats and embedded picture OrcaSlicer and Bambu Studio leave in G-code comments."""
    text = text.replace("\r\n", "\n")
    values: dict[str, str] = {}
    for line in text.split("\n"):
        if line.startswith(";"):
            match = _COMMENT.match(line)
            if match:
                values.setdefault(match[1].lower(), match[2])

    duration = None
    total = re.search(r"^;.*total estimated time:\s*([^;\n]+)", text, re.M)
    if total:
        duration = parse_duration(total[1])
    if duration is None:
        duration = parse_duration(values.get("estimated printing time (normal mode)", ""))

    # Bambu printers get one list of weights; others get a list per filament and a separate total.
    weight, weights = _sum_list(values.get("total filament weight [g]") or values.get("filament used [g]", ""))
    if weight is None:
        weight, _ = _sum_list(values.get("total filament used [g]", ""))

    names = _split_list(values.get("filament_settings_id", "")) or _split_list(values.get("filament_type", ""))
    used = [int(n) - 1 for n in re.findall(r"\d+", values.get("filament", ""))]
    if not used and len(weights) == len(names):
        used = [i for i, grams in enumerate(weights) if grams > 0]

    return PrintInfo(
        printer=values.get("printer_model") or None,
        filament=filament_label(_pick(names, used) or names),
        weight_grams=weight,
        duration_seconds=duration,
        preview=_gcode_thumbnail(text),
    )


def _gcode_thumbnail(text: str) -> bytes | None:
    best, best_area = None, 0
    for match in _THUMBNAIL.finditer(text):
        area = int(match[1]) * int(match[2])
        if area <= best_area:
            continue
        try:
            data = base64.b64decode(re.sub(r"[;\s]", "", match[3]), validate=True)
        except (binascii.Error, ValueError):
            continue
        if data.startswith(PNG_MAGIC):
            best, best_area = data, area
    return best


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()


def parse_gcode_file(path: Path) -> PrintInfo:
    """Read only the start and end of the file, where the comments are; G-code runs to hundreds of MB."""
    with open(path, "rb") as f:
        head = f.read(GCODE_SCAN_BYTES)
        size = f.seek(0, os.SEEK_END)
        f.seek(max(len(head), size - GCODE_SCAN_BYTES))
        tail = f.read()
    info = parse_gcode_comments((head + b"\n" + tail).decode("utf-8", "replace"))
    # The start holds the time it was sliced and the end its stats, so this is enough to tell files apart.
    info.fingerprint = _digest(str(size), hashlib.sha256(head + tail).hexdigest())
    return info


class _Archive:
    """Size-capped, forgiving reads from a .3mf."""

    def __init__(self, archive: zipfile.ZipFile):
        self._zip = archive
        # Some writers store names with a leading slash.
        self.names = {info.filename.lstrip("/"): info for info in archive.infolist()}

    def read(self, name: str, limit: int) -> bytes | None:
        info = self.names.get(name)
        if info is None or info.file_size > limit:
            return None
        return self._zip.read(info)

    def head(self, name: str, size: int) -> str:
        info = self.names.get(name)
        if info is None:
            return ""
        with self._zip.open(info) as f:
            return f.read(size).decode("utf-8", "replace")

    def xml(self, name: str) -> ET.Element | None:
        data = self.read(name, MAX_CONFIG_BYTES)
        # Slicer files never declare entities; refusing them rules out entity-expansion bombs.
        if not data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            return None
        try:
            return ET.fromstring(data)
        except ET.ParseError:
            return None

    def image(self, name: str) -> bytes | None:
        data = self.read(name, MAX_IMAGE_BYTES)
        return data if data and data.startswith(PNG_MAGIC) else None

    def fingerprint(self, plate: int) -> str:
        """Identifies a plate by its checksums, which don't change when the same slice is packed again."""
        gcode = self.names.get(f"Metadata/plate_{plate}.gcode")
        members = [gcode] if gcode else sorted(self.names.values(), key=lambda info: info.filename)
        return _digest(str(plate), *(f"{m.filename.lstrip('/')}:{m.CRC:08x}:{m.file_size}" for m in members))


def _plates(root: ET.Element | None, index_key: str) -> dict[int, ET.Element]:
    plates: dict[int, ET.Element] = {}
    for position, plate in enumerate(root.iter("plate") if root is not None else (), start=1):
        index = _number(_metadata(plate).get(index_key))
        plates[int(index) if index else position] = plate
    return plates


def _metadata(plate: ET.Element | None) -> dict[str, str]:
    if plate is None:
        return {}
    return {m.get("key", ""): m.get("value", "") for m in plate.findall("metadata")}


def parse_3mf_file(path: Path, plate: int | None = None, strict: bool = False) -> PrintInfo:
    """Read one plate of a .3mf. plate is 1-based; by default the first sliced plate is used.

    With strict, a plate that isn't in the file is an error. Otherwise the default plate stands in.
    """
    with zipfile.ZipFile(path) as raw:
        archive = _Archive(raw)
        sliced = _plates(archive.xml("Metadata/slice_info.config"), "index")
        settings = _plates(archive.xml("Metadata/model_settings.config"), "plater_id")

        if strict and plate is not None:
            files = (re.fullmatch(r"Metadata/plate_(\d+)\.(?:gcode|png)", name) for name in archive.names)
            available = sliced or settings or {int(match[1]) for match in files if match} or {1}
            if plate not in available:
                kind = "sliced plates" if sliced else "plates"
                numbers = ", ".join(map(str, sorted(available)))
                raise ShareError(f"There is no plate {plate} in {path.name}. Available {kind}: {numbers}.")

        # A single-plate send can hold just one plate, whatever plate the caller hoped for.
        if plate is None or (sliced and plate not in sliced):
            plate = min(sliced or settings or {1: None})

        project = _project_settings(archive)
        stats = _metadata(sliced.get(plate))
        plate_settings = _metadata(settings.get(plate))

        filaments = sliced[plate].findall("filament") if plate in sliced else []
        presets = project["filament_settings_id"]
        names = [
            next(iter(_pick(presets, [int(_number(f.get("id")) or 0) - 1])), "") or f.get("type", "")
            for f in filaments
        ]
        weight = _number(stats.get("weight"))
        if weight is None:
            weight, _ = _sum_list(",".join(f.get("used_g", "") for f in filaments))
        duration = _number(stats.get("prediction"))

        info = PrintInfo(
            title=clean_title(plate_settings.get("plater_name")) or _model_title(archive),
            printer=next(iter(project["printer_model"]), None) or None,
            filament=filament_label(names),
            weight_grams=weight,
            duration_seconds=round(duration) if duration else None,
            plate=plate,
            preview=_plate_image(archive, plate, plate_settings),
            fingerprint=archive.fingerprint(plate),
        )
        if None in (info.printer, info.filament, info.weight_grams, info.duration_seconds):
            info = info.filled_from(
                parse_gcode_comments(archive.head(f"Metadata/plate_{plate}.gcode", GCODE_SCAN_BYTES))
            )
        if info.filament is None:
            info.filament = filament_label(presets or project["filament_type"])
        return info


def _project_settings(archive: _Archive) -> dict[str, list[str]]:
    try:
        raw = json.loads(archive.read("Metadata/project_settings.config", MAX_CONFIG_BYTES) or b"{}")
    except ValueError:
        raw = {}
    out = {}
    for key in ("printer_model", "filament_settings_id", "filament_type"):
        value = raw.get(key) if isinstance(raw, dict) else None
        out[key] = [str(v) for v in value] if isinstance(value, list) else [value] if isinstance(value, str) else []
    return out


def _model_title(archive: _Archive) -> str | None:
    # Metadata comes first in this file, which can hold the whole mesh; read only its start.
    match = re.search(r'<metadata name="Title">([^<]*)</metadata>', archive.head("3D/3dmodel.model", 64 * 1024))
    return clean_title(html.unescape(match[1])) if match else None


def _plate_image(archive: _Archive, plate: int, plate_settings: Mapping[str, str]) -> bytes | None:
    names = [plate_settings.get("thumbnail_file", ""), f"Metadata/plate_{plate}.png"]
    # The project cover may show a different plate, so it comes last. Biggest first.
    covers = [n for n in archive.names if re.fullmatch(r"Auxiliaries/\.thumbnails/thumbnail_\w+\.png", n)]
    names += sorted(covers, key=lambda n: archive.names[n].file_size, reverse=True)
    return next((image for image in map(archive.image, names) if image), None)


def _check_print_file(path: Path) -> None:
    """Refuse whatever is not a print file, before anything is read from it.

    The path comes from the command line or from OrcaSlicer, and may be a link, so it is judged
    by the file it leads to. Raises OSError when there is no such file.
    """
    if Path(os.path.realpath(path)).suffix.lower() not in PRINT_SUFFIXES:
        raise ShareError(f"{path.name} is not a .3mf or G-code file.")
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ShareError(f"{path.name} is not a regular file.")


def read_print(path: Path | str, plate: int | None = None, strict: bool = False) -> PrintInfo:
    """Read any supported file. Raises OSError or ShareError when it cannot be read.

    strict: raise ShareError when the file doesn't have that plate, instead of using another one.
    """
    path = Path(path)
    _check_print_file(path)
    if path.suffix.lower() == ".3mf":
        try:
            return parse_3mf_file(path, plate, strict)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
            raise ShareError(f"{path.name} is not a readable .3mf file.") from exc
    if strict and plate is not None:
        raise ShareError(f"{path.name} holds a single plate. Choosing a plate only works with .3mf files.")
    return parse_gcode_file(path)


# ---------------------------------------------------------------------------
# Building and sending the post (docs/API_CONTRACT.md, section 9)
# ---------------------------------------------------------------------------


def format_duration(seconds: int | None) -> str:
    if not seconds:
        return ""
    hours, minutes = divmod(max(1, round(seconds / 60)), 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def render_caption(template: str, info: PrintInfo) -> str:
    values = {
        "printer": info.printer or "my printer",
        "title": info.title or "",
        "filament": info.filament or "",
        "weight": f"{info.weight_grams:g}g" if info.weight_grams else "",
        "duration": format_duration(info.duration_seconds),
    }
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m[1], m[0]), template).strip()


def event_id(trigger: str, printer: str | None, print_key: str, moment: int | None = None) -> str:
    """The server posts each id once, ever, so moment is what lets the same plate be shared again later.

    Leave it out to identify a file, however often it is shared.
    """
    return "orcaslicer:" + _digest(trigger, printer or "", print_key, "" if moment is None else str(moment))


def build_payload(info: PrintInfo, caption_template: str, event: str) -> dict[str, Any]:
    title = info.title or "Untitled print"
    metadata = {
        "printerName": info.printer,
        "filament": info.filament,
        "weightGrams": info.weight_grams,
        "durationSeconds": info.duration_seconds,
        "modelTitle": title,
    }
    return {
        "type": "printed",
        "title": title,
        "caption": render_caption(caption_template, info),
        "eventId": event,
        "metadata": {k: v for k, v in metadata.items() if v is not None},
    }


def encode_multipart(payload: Mapping[str, Any], preview: bytes | None) -> tuple[bytes, str]:
    boundary = f"printshare-{uuid.uuid4().hex}"
    parts = [('name="payload"', "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode())]
    if preview:
        # Not mimetypes: it reads system files the plugin has no permission for.
        parts.append(('name="kind"', "text/plain; charset=utf-8", b"plate_preview"))
        parts.append(('name="file"; filename="plate_preview.png"', "image/png", preview))
    body = b"".join(
        f"--{boundary}\r\nContent-Disposition: form-data; {disposition}\r\nContent-Type: {kind}\r\n\r\n".encode()
        + data
        + b"\r\n"
        for disposition, kind, data in parts
    )
    return body + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would replay our headers, ingest token included, to wherever a redirect points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _open_json(request: urllib.request.Request, timeout: float) -> dict[str, Any]:
    # Cloudflare, in front of the production API, rejects urllib's default user agent.
    request.add_header("User-Agent", f"PrintShare-OrcaSlicer/{VERSION}")
    request.add_header("Accept", "application/json")
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
        body = response.read(MAX_CONFIG_BYTES)
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ShareError("That address answered, but not like a PrintShare server. Check the server URL.")
    return data


def _http_error(exc: urllib.error.HTTPError) -> ShareError:
    with exc:
        return _describe_http_error(exc)


def _describe_http_error(exc: urllib.error.HTTPError) -> ShareError:
    if exc.code == 401:
        return ShareError("Ingest token was rejected by server. Copy it again from Profile > Connect Printer.")
    if 300 <= exc.code < 400:
        return ShareError(f"The server redirects to {exc.headers.get('Location', 'another address')}. Use that as the server URL.")
    try:
        message = str(json.loads(exc.read(64 * 1024))["error"]["message"])[:300]
    except (OSError, ValueError, KeyError, TypeError):
        message = str(exc.reason)
    return ShareError(f"The server answered with an error (HTTP {exc.code}): {message}")


def _not_processed(exc: BaseException) -> bool:
    """True when the server cannot have made a post, so sending it again cannot post twice."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (429, 503)
    return isinstance(_reason(exc), (ConnectionRefusedError, socket.gaierror))


def _reason(exc: BaseException) -> Any:
    """urllib wraps connection problems, including OrcaSlicer's permission refusals, in URLError."""
    return getattr(exc, "reason", exc)


def _unreachable(exc: BaseException, server_url: str) -> Exception:
    reason = _reason(exc)
    if isinstance(reason, PermissionError):
        return reason
    return ShareError(f"Could not reach {server_url}: {reason or type(reason).__name__}")


def _get_json(
    server_url: str, path: str, timeout: float, headers: Mapping[str, str] = {}, allow_insecure_http: bool = False
) -> dict[str, Any]:
    try:
        url = api_url(server_url, path, allow_insecure_http)
        return _open_json(urllib.request.Request(url, headers=dict(headers)), timeout)
    except urllib.error.HTTPError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise _unreachable(exc, server_url) from exc


def check_server(server_url: str, timeout: float = HTTP_TIMEOUT_SECONDS, allow_insecure_http: bool = False) -> str:
    """Ask the server for its health. Returns its version; raises ShareError."""
    try:
        health = _get_json(server_url, "/v1/health", timeout, allow_insecure_http=allow_insecure_http)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    if health.get("ok") is not True:
        raise ShareError("That address answered, but not like a PrintShare server. Check the server URL.")
    return str(health.get("version", "unknown"))


def check_connection(
    server_url: str, token: str, timeout: float = HTTP_TIMEOUT_SECONDS, allow_insecure_http: bool = False
) -> str:
    """Have the server verify the token. Returns whose it is; raises ShareError unless it was accepted."""
    check_token(token)
    try:
        reply = _get_json(server_url, "/v1/ingest/verify", timeout, {"X-Ingest-Token": token}, allow_insecure_http)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise _http_error(exc) from exc
        exc.close()
        version = check_server(server_url, timeout, allow_insecure_http)
        raise ShareError(
            f"Reached PrintShare {version}, but that server is too old to check ingest tokens, so yours "
            "was not verified. Update the server, or share a print to try the token."
        ) from exc
    user = reply.get("user")
    handle = user.get("handle") if isinstance(user, dict) else None
    if reply.get("ok") is not True or not isinstance(handle, str):
        raise ShareError("That address answered, but not like a PrintShare server. Check the server URL.")
    name = user.get("displayName")
    return f"Connected as @{handle.lstrip('@')}" + (f" ({name})" if name else "")


def upload(
    config: Config,
    payload: Mapping[str, Any],
    preview: bytes | None,
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    sleep: Callable[[float], Any] = time.sleep,
) -> dict[str, Any]:
    """Create the post and return it. Raises ShareError (or PermissionError inside OrcaSlicer)."""
    check_token(config.ingest_token)
    url = api_url(config.server_url, "/v1/ingest/webhook", config.allow_insecure_http)
    body, content_type = encode_multipart(payload, preview)
    for delay in (*RETRY_DELAYS_SECONDS, None):
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Content-Type", content_type)
        request.add_header("X-Ingest-Token", config.ingest_token)
        try:
            post = _open_json(request, timeout).get("post")
            return post if isinstance(post, dict) else {}
        except (OSError, http.client.HTTPException) as exc:
            if delay is not None and _not_processed(exc):
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                sleep(delay)
                continue
            if isinstance(exc, urllib.error.HTTPError):
                raise _http_error(exc) from exc
            raise _unreachable(exc, config.server_url) from exc
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Deciding what to share, and when
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Export:
    path: Path
    name: str
    plate: int | None


@dataclass(eq=False)
class Job:
    """One print that may be shared."""

    name: str
    path: Path | None = None
    plate: int | None = None  # 1-based
    device: str = ""
    at: float = field(default_factory=time.time)  # when it was sent or exported
    printing: bool = False  # the printer has been seen working on it
    fallback: PrintInfo | None = None
    info: PrintInfo | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


@dataclass
class _Claim:
    """A recent share, remembered so the same print isn't posted twice."""

    at: float
    moment: int
    failed: bool = False


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _is_slicer_temp(path: Path) -> bool:
    return re.fullmatch(r"\.\d+\.\d+\.gcode", path.name) is not None


def _code_ok(ctx: Any) -> bool:
    code = getattr(ctx, "code", None)
    return code is None or getattr(code, "name", str(code)) == "Ok"


class AutoShare:
    """Turns lifecycle events into shares. Knows nothing about OrcaSlicer beyond event names."""

    def __init__(
        self,
        *,
        load_config: Callable[[], Config],
        log: Callable[[str], None],
        notify: Callable[[str, bool], None] = lambda message, is_error: None,
        host_info: Callable[[], PrintInfo] = PrintInfo,
        current_plate: Callable[[], int | None] = lambda: None,
        ensure_network: Callable[[str], None] = lambda url: None,
        temp_root: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        self._load_config = load_config
        self._log = log
        self._notify = notify
        self._host_info = host_info
        self._current_plate = current_plate
        self._ensure_network = ensure_network
        self._temp_root = temp_root
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._exports: dict[Path, Export] = {}  # latest last
        self._sent: dict[tuple[str, str, str], Job] = {}  # still being sent
        self._on_printer: dict[str, Job] = {}  # the last job sent to each printer, by device id
        self._status: dict[str, str] = {}  # each printer's last known status, by device id
        self._recent: dict[str, _Claim] = {}
        self._project: Path | None = None
        self._asked_for: set[Path] = set()
        self._stopping = threading.Event()

    # -- events -----------------------------------------------------------

    def handle(self, event: str, ctx: Any) -> threading.Thread | None:
        """Handle one lifecycle event. Returns the upload thread when a share was started."""
        name = getattr(ctx, "name", "") or ""
        if event in ("NewProject", "ProjectClosed"):
            self._forget_project()
        elif event == "ProjectOpened":
            self._forget_project()
            self._project = Path(name) if name else None
        elif event == "ProjectAfterSave":
            self._project = Path(name) if name else None
        elif event == "GCodeExportFinished" and _code_ok(ctx) and getattr(ctx, "msg", ""):
            export = Export(Path(ctx.msg), name, self._current_plate())
            with self._lock:
                self._exports.pop(export.path, None)
                self._exports[export.path] = export
            return self._start("on_export", Job(name, export.path, export.plate, at=self._wall_clock()))
        elif event == "PrintJobStarted":
            job = self._new_job(ctx)
            with self._lock:
                self._sent[self._job_key(ctx)] = job
                while len(self._sent) > 32:
                    self._sent.pop(next(iter(self._sent)))
                if job.device:
                    self._on_printer[job.device] = job
            return self._start("on_send", job)
        elif event == "PrintJobFinished":
            with self._lock:
                job = self._sent.pop(self._job_key(ctx), None)
                if not _code_ok(ctx) and job and self._on_printer.get(job.device) is job:
                    del self._on_printer[job.device]
            if _code_ok(ctx):
                job = job or self._new_job(ctx)
                self._read_ahead(job)
                return self._start("on_upload_done", job)
        elif event == "PrintStateChanged":
            job = self._finished_job(name, str(getattr(ctx, "msg", "") or "").strip().upper())
            if job:
                return self._start("on_print_complete", job)
        return None

    def stop(self) -> None:
        self._stopping.set()

    @staticmethod
    def _job_key(ctx: Any) -> tuple[str, str, str]:
        return tuple(str(getattr(ctx, key, "") or "") for key in ("name", "device_id", "job_id"))

    def _new_job(self, ctx: Any) -> Job:
        path, plate = self._find_sent(getattr(ctx, "source", ""))
        device = str(getattr(ctx, "device_id", "") or "")
        return Job(getattr(ctx, "name", "") or "", path, plate, device, at=self._wall_clock())

    def _finished_job(self, device: str, status: str) -> Job | None:
        """Follow a printer's status. Returns the job sent from here that has just finished printing.

        The first status after connecting can be left over from an earlier print, so a job only
        counts as finished once the printer has been seen working on it.
        """
        if status not in ACTIVE_STATUSES | FINISHED_STATUSES | FAILED_STATUSES | {"IDLE"}:
            return None  # empty or unknown, such as while reconnecting
        with self._lock:
            before, self._status[device] = self._status.get(device), status
            job = self._on_printer.get(device)
            if job and status in ACTIVE_STATUSES:
                job.printing = True
            if status in ACTIVE_STATUSES or before not in ACTIVE_STATUSES or (job and not job.printing):
                return None
            self._on_printer.pop(device, None)
        # The status is followed in every mode, so that a change of settings takes effect at once.
        if status in FAILED_STATUSES or self._load_config().trigger_mode != "on_print_complete":
            return None
        if status == "IDLE":
            # Printers report a finish or a failure first. Going straight to idle can mean that report
            # was missed, or that the print was stopped or lost power, so it has to be plausible.
            expected = job and job.info and job.info.duration_seconds or 0
            if before not in PRINTING_STATUSES or (job and self._wall_clock() - job.at < expected / 2):
                self._log("Not shared: a printer went idle without reporting that its print finished.")
                return None
        if job is None:
            self._log("Not shared: a print finished that was not sent from OrcaSlicer since it was opened.")
        return job

    def _read_ahead(self, job: Job) -> None:
        """Read a job's details as it is sent: by the time it has printed, its file may be gone."""
        config = self._load_config()
        if config.enabled and config.trigger_mode == "on_print_complete":
            self._set_fallback(job)
            threading.Thread(target=self._read, args=(job,), name="printshare-read", daemon=True).start()

    def _forget_project(self) -> None:
        with self._lock:
            self._exports.clear()
        self._project = None

    # -- finding the files ------------------------------------------------

    def _find_sent(self, source: str) -> tuple[Path | None, int | None]:
        """The file behind the print being sent, and the 1-based plate to read from it."""
        with self._lock:
            exports = list(self._exports.values())
        plate = self._current_plate()
        candidates: list[tuple[float, Path]] = []
        for export in exports:
            if export.path.suffix.lower() == ".3mf":
                sent, sliced_at = export.path, 0.0
            else:
                sent, sliced_at = export.path.with_suffix(".3mf"), _mtime(export.path) or 0.0
            written = _mtime(sent)
            if written is not None and written >= sliced_at:
                candidates.append((written, sent))
        candidates += self._temp_3mfs()

        # The .3mf is written as the print is sent, so an old one belongs to an earlier print. Jobs
        # in the multi-printer queue can start long after their file was written.
        newest = max(candidates, default=None)
        if newest and (source == "task_manager" or time.time() - newest[0] < FRESH_3MF_SECONDS):
            return newest[1], plate
        # OrcaSlicer always writes that .3mf for its own sends. Without one, this job is something
        # else (such as reprinting a file on the printer), and the last slice would be a wrong guess.
        latest = exports[-1] if exports else None
        if latest and not _is_slicer_temp(latest.path):
            return latest.path, latest.plate
        return None, plate

    def _temp_3mfs(self) -> list[tuple[float, Path]]:
        """Sent files in this OrcaSlicer's own temporary folder, for plates sliced before we loaded."""
        if self._temp_root is None:
            return []
        found = []
        try:
            for path in self._temp_root.glob(f"*/*/Metadata/.{os.getpid()}.*.3mf"):
                written = _mtime(path)
                if written is not None and not path.name.endswith("_config.3mf"):
                    found.append((written, path))
        except OSError as exc:
            self._log(f"Could not look for sent files: {exc}")
        return found

    def _find_current(self) -> tuple[Path | None, int | None]:
        """The best file for the plate on screen, for manual shares."""
        with self._lock:
            exports = list(self._exports.values())
        plate = self._current_plate()
        for export in reversed(exports):
            if plate in (None, export.plate) or export.plate is None:
                if export.path.suffix.lower() != ".3mf":
                    sent = export.path.with_suffix(".3mf")
                    written, sliced_at = _mtime(sent), _mtime(export.path)
                    if written is not None and written >= (sliced_at or 0.0):
                        return sent, plate
                if _mtime(export.path) is not None:
                    return export.path, plate
        return self._project, plate

    # -- sharing ----------------------------------------------------------

    def _start(self, trigger: str, job: Job) -> threading.Thread | None:
        config = self._load_config()
        if not config.enabled or config.trigger_mode != trigger:
            return None
        if not config.ingest_token and not config.dry_run:
            self._log("Not shared: no ingest token is set.")
            return None
        # The temporary file name identifies the plate, and stays the same when it is sent again.
        signature = _digest(trigger, job.device, job.name, str(job.path and job.path.with_suffix("")))
        moment = self._claim(signature, job.at)
        if moment is None:
            self._log(f"Skipped '{job.name}': already shared in the last {DEDUPE_WINDOW_SECONDS // 60} minutes.")
            return None
        try:
            self._set_fallback(job)
            thread = threading.Thread(
                target=self._run, args=(config, signature, moment, job), name="printshare-upload", daemon=True
            )
            thread.start()
        except BaseException:
            self._release(signature)
            raise
        return thread

    def _set_fallback(self, job: Job) -> None:
        """Without a file, the job may not come from the open project, so only its printer is a fair guess."""
        if job.fallback is None:
            job.fallback = PrintInfo(printer=self._host_info().printer) if job.path is None else PrintInfo()

    def _read(self, job: Job) -> PrintInfo:
        with job.lock:
            if job.info is None:
                info = PrintInfo(title=clean_title(job.name))
                if job.path is not None:
                    try:
                        info = info.filled_from(read_print(job.path, job.plate))
                    except (OSError, ShareError) as exc:
                        self._log(f"Sharing without print details, could not read {job.path}: {exc}")
                job.info = info.filled_from(job.fallback or PrintInfo())
            return job.info

    def _run(self, config: Config, signature: str, moment: int, job: Job) -> None:
        try:
            info = self._read(job)
            if config.trigger_mode == "on_print_complete" and config.caption_template == DEFAULTS["caption_template"]:
                config = replace(config, caption_template=PRINT_COMPLETE_CAPTION)
            event = event_id(
                config.trigger_mode, job.device or info.printer, _digest(job.name, info.fingerprint or ""), moment
            )
            message = self._send(config, info, event, wait_for_permission=True)
        except Exception as exc:  # a background thread has nobody to raise to
            self._release(signature)
            self._log(f"Could not share '{job.name}': {type(exc).__name__}: {exc}")
            self._notify(f"PrintShare: {_explain(exc, config)}", True)
        else:
            self._notify(f"PrintShare: {message}", False)

    def _send(self, config: Config, info: PrintInfo, event: str, *, wait_for_permission: bool) -> str:
        payload = build_payload(info, config.caption_template, event)
        preview = info.preview if config.include_plate_preview else None
        if config.dry_run:
            picture = f"{len(preview)} byte picture" if preview else "no picture"
            self._log(f"Dry run, not sent ({picture}): {json.dumps(payload, ensure_ascii=False)}")
            return f"Dry run: '{payload['title']}' was logged, not posted."
        # Checked first, so that OrcaSlicer is not asked for access to a server that is then refused.
        api_url(config.server_url, "", config.allow_insecure_http)
        try:
            self._ensure_network(config.server_url)
        except PermissionError:
            # Off the main thread OrcaSlicer refuses first and asks the user second.
            if not wait_for_permission or self._stopping.wait(PERMISSION_RETRY_SECONDS):
                raise
            self._ensure_network(config.server_url)
        post = upload(config, payload, preview, sleep=self._stopping.wait)
        self._log(f"Shared '{payload['title']}' as {post.get('id', 'a new post')}.")
        return f"Shared '{payload['title']}'."

    def share_now(self) -> str:
        """Share the current plate and wait for the result. Raises when it could not be shared."""
        config = self._load_config()
        path, plate = self._find_current()
        info = PrintInfo()
        if path is not None:
            try:
                info = read_print(path, plate)
            except PermissionError:
                # Ask once per file; if the answer was no, share without its details.
                if path not in self._asked_for:
                    self._asked_for.add(path)
                    raise
            except (OSError, ShareError) as exc:
                self._log(f"Could not read {path}: {exc}")
        with self._lock:
            exported = next((e.name for e in reversed(self._exports.values()) if e.path.stem == (path and path.stem)), None)
        titles = PrintInfo(title=clean_title(self._project.name if self._project else exported))
        info = info.filled_from(titles).filled_from(self._host_info())
        moment = int(self._wall_clock() // DEDUPE_WINDOW_SECONDS)
        event = event_id("manual", info.printer, _digest(info.title or "", info.fingerprint or ""), moment)
        return self._send(config, info, event, wait_for_permission=False)

    def _claim(self, signature: str, at: float) -> int | None:
        """Reserve a share, or return None if it was made recently. Returns the moment for its event id.

        Trying a failed share again keeps its moment, in case the server did make the post.
        """
        now = self._clock()
        with self._lock:
            self._recent = {k: c for k, c in self._recent.items() if now - c.at < DEDUPE_WINDOW_SECONDS}
            earlier = self._recent.get(signature)
            if earlier and not earlier.failed:
                return None
            moment = earlier.moment if earlier else int(at // DEDUPE_WINDOW_SECONDS)
            self._recent[signature] = _Claim(now, moment)
            return moment

    def _release(self, signature: str) -> None:
        with self._lock:
            if signature in self._recent:
                self._recent[signature].failed = True


def _explain(exc: BaseException, config: Config) -> str:
    if isinstance(exc, ShareError):
        return str(exc)
    if isinstance(exc, PermissionError):
        host = urllib.parse.urlsplit(config.server_url).hostname or config.server_url
        return (
            f"OrcaSlicer needs your permission before PrintShare can continue (server: {host}). "
            "Choose Yes when it asks, then try again."
        )
    return f"Something went wrong ({type(exc).__name__}: {exc})."


# ---------------------------------------------------------------------------
# Settings page (shown in OrcaSlicer's Plugins dialog, using its window.orca bridge)
# ---------------------------------------------------------------------------

_PAGE_STYLE = """
<style>
  :root {
    --ink: var(--orca-fg, #161614); --paper: var(--orca-bg, #ffffff);
    --rule: var(--orca-border, #e7e5df); --quiet: var(--orca-muted, #6b6963);
    --live: var(--orca-accent, #16a34a); --live-ink: var(--orca-accent-fg, #ffffff);
    --ui: var(--orca-font, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --ink: var(--orca-fg, #f5f5f2); --paper: var(--orca-bg, #1b1b19);
      --rule: var(--orca-border, #2e2e2a); --quiet: var(--orca-muted, #9b9990);
      --live: var(--orca-accent, #22c55e);
    }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body { margin: 0; background: var(--paper); color: var(--ink); font: 13px/1.45 var(--ui); }
  .panel { display: flex; flex-direction: column; height: 100%; }
  .body { flex: 1; min-height: 0; overflow: auto; padding: 14px 16px; }
  .field { padding: 10px 0; border-bottom: 1px solid var(--rule); }
  .field:last-child { border-bottom: 0; }
  .toggle { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
  .field label { font-weight: 600; }
  .desc { margin: 2px 0 0; font-size: 11.5px; color: var(--quiet); }
  .row { display: flex; gap: 8px; margin-top: 6px; }
  input[type="text"], input[type="password"], input[type="url"], select {
    flex: 1; min-width: 0; width: 100%; padding: 6px 8px; font: 13px/1.3 var(--ui);
    color: var(--ink); background: var(--paper); border: 1px solid var(--rule); border-radius: 6px;
  }
  input[type="checkbox"] { width: 16px; height: 16px; margin: 2px 0 0; accent-color: var(--live); flex-shrink: 0; }
  .foot { display: flex; align-items: center; gap: 10px; padding: 10px 16px; border-top: 1px solid var(--rule); }
  .state { flex: 1; font-size: 11.5px; color: var(--quiet); }
  button {
    font: 12.5px/1 var(--ui); padding: 7px 14px; border-radius: 6px; cursor: pointer;
    border: 1px solid var(--rule); background: transparent; color: var(--ink);
  }
  button.go { border-color: var(--live); background: var(--live); color: var(--live-ink); }
  button:disabled { opacity: .45; cursor: default; }
  :focus-visible { outline: 2px solid var(--live); outline-offset: 2px; }
</style>
"""

_CONFIG_PAGE = _PAGE_STYLE + """
<div class="panel" id="panel">
  <div class="body">
    <div class="field toggle">
      <div><label for="enabled">Enabled</label>
        <p class="desc">Turn this off to stop all sharing, including the manual action.</p></div>
      <input type="checkbox" id="enabled">
    </div>
    <div class="field">
      <label for="ingest_token">Personal ingest token</label>
      <div class="row">
        <input type="password" id="ingest_token" placeholder="ing_..." autocomplete="off" spellcheck="false">
        <button type="button" id="reveal" aria-pressed="false">Show</button>
      </div>
      <p class="desc">On printshare.app, open Profile &rarr; Connect Printer and copy your token.
        Pasting the whole webhook URL works too.</p>
    </div>
    <div class="field">
      <label for="trigger_mode">Share a print</label>
      <div class="row">
        <select id="trigger_mode">
          <option value="on_upload_done">When my printer has received it</option>
          <option value="on_send">As soon as I press Send</option>
          <option value="on_print_complete">When it has finished printing</option>
          <option value="on_export">Every time I slice</option>
          <option value="manual_only">Only when I choose to</option>
        </select>
      </div>
      <p class="desc" id="mode_desc"></p>
    </div>
    <div class="field">
      <label for="caption_template">Caption</label>
      <div class="row"><input type="text" id="caption_template" maxlength="1000"></div>
      <p class="desc">You can use {printer}, {title}, {filament}, {weight} and {duration}.</p>
    </div>
    <div class="field toggle">
      <div><label for="include_plate_preview">Include the plate picture</label>
        <p class="desc">Attaches the slicer's picture of the plate.</p></div>
      <input type="checkbox" id="include_plate_preview">
    </div>
    <div class="field">
      <label for="server_url">Server URL</label>
      <div class="row"><input type="url" id="server_url" placeholder="http://127.0.0.1:4000" spellcheck="false"></div>
      <p class="desc">Change this only if you run your own PrintShare server. After saving, run
        &ldquo;PrintShare Auto-Share&rdquo; once so OrcaSlicer can ask for access to it.</p>
    </div>
    <div class="field toggle">
      <div><label for="allow_insecure_http">Allow a server without https</label>
        <p class="desc">Only for a server on your own network. Your ingest token is then sent unencrypted,
          so anyone on that network can read it.</p></div>
      <input type="checkbox" id="allow_insecure_http">
    </div>
    <div class="field toggle">
      <div><label for="dry_run">Dry run</label>
        <p class="desc">Writes what would be posted to the plugin log. Nothing is sent.</p></div>
      <input type="checkbox" id="dry_run">
    </div>
  </div>
  <div class="foot">
    <span class="state" id="state" role="status"></span>
    <button type="button" id="restore">Restore defaults</button>
    <button type="button" id="save" class="go">Save</button>
  </div>
</div>
<script>
(function () {
  var DEFAULTS = __DEFAULTS__;
  var KEYS = Object.keys(DEFAULTS);
  var DEFAULT_SERVER = DEFAULTS.server_url;
  var ALIASES = __ALIASES__;
  var LOCAL = /^http:\\/\\/(localhost|127\\.0\\.0\\.1|\\[::1\\])(:\\d+)?(\\/|$)/i;
  var MODE_DESC = {
    on_upload_done: "Posts once the job has been sent. Cancelled and failed sends are not posted.",
    on_send: "Posts when sending starts, even if you then cancel it.",
    on_print_complete: "Posts when a print you sent from here finishes. OrcaSlicer has to stay open and connected to the printer until then. The default caption becomes \\"Just finished on {printer}!\\".",
    on_export: "Posts each new slice, even ones you never print. Useful if you print from an SD card.",
    manual_only: "Nothing is posted until you run \\"Share Current Print to PrintShare\\"."
  };
  var orca = window.orca;
  var context = orca && orca.getContext ? orca.getContext() : {};
  var stored = {};
  var $ = function (id) { return document.getElementById(id); };
  var isFlag = function (key) { return typeof DEFAULTS[key] === "boolean"; };

  function read() {
    var out = {};
    KEYS.forEach(function (k) { out[k] = isFlag(k) ? $(k).checked : $(k).value.trim(); });
    return out;
  }
  function problem(cfg) {
    if (cfg.server_url && !/^https?:\\/\\/[^\\s\\/]+/i.test(cfg.server_url)) return "The server URL must start with http:// or https://.";
    // api_url does the same in Python, and is what decides.
    if (/^http:/i.test(cfg.server_url) && !LOCAL.test(cfg.server_url) && !cfg.allow_insecure_http) {
      return "That server URL is not https, so your token would be sent unencrypted. Use https://, or turn on \\"Allow a server without https\\".";
    }
    if (cfg.enabled && !cfg.dry_run && !cfg.ingest_token) return "Add your ingest token to start sharing.";
    return "";
  }
  // Replaces a pasted webhook URL with the token in it. Config.from_mapping does the same in Python.
  function tidyToken() {
    var text = $("ingest_token").value.trim().replace(/^["']+|["']+$/g, "");
    var token = /(?:^|[?&])token=([^&#\\s]+)/.exec(text);
    if (!token) return "";
    try { $("ingest_token").value = decodeURIComponent(token[1]); } catch (e) { return ""; }
    var server = /^(https?:\\/\\/[^\\s?#]+?)\\/v1\\//i.exec(text);
    var current = $("server_url").value.trim().replace(/\\/+$/, "");
    if (!server || server[1] === current) return "Found the token in that URL.";
    if (current && current !== DEFAULT_SERVER) return "Found the token in that URL. The server URL was left as it is.";
    $("server_url").value = server[1];
    return "Found the token and the server URL.";
  }
  function refresh(note) {
    var cfg = read();
    var dirty = KEYS.some(function (k) { return cfg[k] !== stored[k]; });
    $("mode_desc").textContent = MODE_DESC[cfg.trigger_mode] || "";
    $("save").disabled = !!context.readOnly || !dirty;
    $("restore").disabled = !!context.readOnly;
    $("state").textContent = context.readOnly ? "These settings are read-only."
      : note || problem(cfg) || (dirty ? "Unsaved changes" : "");
  }
  function show(cfg) {
    KEYS.forEach(function (k) {
      if (isFlag(k)) $(k).checked = !!cfg[k]; else $(k).value = cfg[k];
      $(k).disabled = !!context.readOnly;
    });
  }
  function load(cfg, note) {
    var merged = {};
    KEYS.forEach(function (k) {
      var value = cfg ? cfg[k] : undefined;
      merged[k] = typeof value === typeof DEFAULTS[k] ? value : DEFAULTS[k];
    });
    merged.trigger_mode = ALIASES[merged.trigger_mode] || merged.trigger_mode;
    if (!MODE_DESC[merged.trigger_mode]) merged.trigger_mode = "manual_only";
    stored = merged;
    show(merged);
    refresh(note);
  }

  // OrcaSlicer shows this page in a sandbox where submitting a form does nothing.
  $("panel").addEventListener("input", function (event) {
    refresh(event.target === $("ingest_token") ? tidyToken() : "");
  });
  $("save").addEventListener("click", function () {
    if (orca) orca.saveConfig(read());
  });
  $("restore").addEventListener("click", function () {
    if (context.scope === "preset") { if (orca) orca.restoreDefaults(); return; }
    // The host's own restore would also erase the token, so only the form is reset here.
    var token = read().ingest_token;
    show(DEFAULTS);
    $("ingest_token").value = token;
    refresh();
  });
  $("reveal").addEventListener("click", function () {
    var hidden = $("ingest_token").type === "password";
    $("ingest_token").type = hidden ? "text" : "password";
    this.textContent = hidden ? "Hide" : "Show";
    this.setAttribute("aria-pressed", String(hidden));
  });

  load(orca ? orca.getConfig() : {});
  if (orca && orca.onConfig) {
    var first = true;
    orca.onConfig(function (cfg) {
      if (first) { first = false; return; }
      if (orca.getContext) context = orca.getContext();
      load(cfg, "Saved");
    });
  }
})();
</script>
"""

_MANUAL_PAGE = _PAGE_STYLE + f"""
<div class="body"><p>This action uses the settings of <b>{CAP_AUTO_NAME}</b>. Select it to change them.</p></div>
"""


def get_config_ui_html() -> str:
    page = _CONFIG_PAGE.replace("__ALIASES__", json.dumps(TRIGGER_ALIASES))
    return page.replace("__DEFAULTS__", json.dumps(DEFAULTS).replace("<", "\\u003c"))


# ---------------------------------------------------------------------------
# OrcaSlicer glue (active only inside OrcaSlicer)
# ---------------------------------------------------------------------------

try:
    import orca as _orca  # type: ignore[import-not-found]
except ImportError:
    _orca = None


def ensure_network_permission(server_url: str) -> None:
    """Have OrcaSlicer check, and if needed ask for, access to the server's host.

    OrcaSlicer judges network access by the audit events Python raises. Raising one that names just
    scheme://host makes the user's Yes cover the server once, instead of one prompt per API URL.
    With no audit hook installed (the command line) this does nothing.
    """
    # Nothing is sent from here. Whoever sends decides about plain http.
    parts = urllib.parse.urlsplit(api_url(server_url, "", allow_insecure_http=True))
    host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
    sys.audit("urllib.Request", f"{parts.scheme}://{host}", None, {}, "GET")


if _orca is not None:

    def _host_print_info() -> PrintInfo:
        """What the selected presets and open project can tell us when there is no sliced file."""
        info = PrintInfo()
        try:
            bundle = _orca.host.preset_bundle()
            printer = bundle.current_printer_preset()
            info.printer = printer.config_value("printer_model") or printer.name or None
            info.filament = filament_label([str(name) for name in bundle.current_filament_preset_names()])
        except Exception as exc:
            _log(f"Could not read the selected presets: {exc}")
        try:
            objects = _orca.host.model().objects()
            info.title = clean_title(objects[0].name) if objects else None
        except Exception as exc:
            _log(f"Could not read the open project: {exc}")
        return info

    def _host_current_plate() -> int | None:
        try:
            return int(_orca.host.model().current_plate_index()) + 1
        except Exception:
            return None

    _log_lock = threading.Lock()

    def _log(message: str) -> None:
        """Append to the plugin's own log. Config hides its token from repr, and redact() any that still turn up."""
        try:
            path = Path(_orca.host.plugin.storage()) / "printshare.log"
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {redact(message)}\n"
            with _log_lock:
                if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
                    path.write_bytes(path.read_bytes()[-MAX_LOG_BYTES // 2 :])
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass  # logging must never get in the way of a print

    def _notify(message: str, is_error: bool) -> None:
        try:
            levels = _orca.host.ui.NotificationLevel
            level = levels.WarningNotificationLevel if is_error else levels.RegularNotificationLevel
            _orca.host.ui.push_notification(level, message)
        except Exception as exc:
            _log(f"Could not show a notification: {exc}")

    # The manual action shares the listener's settings and its record of recent exports.
    _listener: "PrintShareAutoShare | None" = None

    def _orca_temp_root() -> Path:
        return Path(tempfile.gettempdir()) / "orcaslicer_model"

    class PrintShareAutoShare(_orca.script.ScriptPluginCapabilityBase):
        share: AutoShare | None = None

        def get_name(self):
            return CAP_AUTO_NAME

        def get_default_config(self):
            return dict(DEFAULTS)

        def has_config_ui(self):
            return True

        def get_config_ui(self):
            return get_config_ui_html()

        def load_config(self) -> Config:
            try:
                return Config.from_mapping(json.loads(self.get_config()))
            except (TypeError, ValueError):
                return Config()

        def on_load(self):
            global _listener
            self.share = AutoShare(
                load_config=self.load_config,
                log=_log,
                notify=_notify,
                host_info=_host_print_info,
                current_plate=_host_current_plate,
                ensure_network=ensure_network_permission,
                temp_root=_temp_root,
            )
            _listener = self

        def on_unload(self):
            global _listener
            if self.share is not None:
                self.share.stop()
            _listener = None

        def on_lifecycle_event(self, event, ctx):
            # Runs on the thread that is slicing or sending, so it only looks files up and starts a thread.
            if self.share is None:
                return
            try:
                self.share.handle(getattr(event, "name", str(event)), ctx)
            except Exception as exc:
                _log(f"Ignored a problem while handling an event: {type(exc).__name__}: {exc}")

        def execute(self):
            """Running the listener by hand checks the connection and the token."""
            config = self.load_config()
            allowed = config.allow_insecure_http
            try:
                api_url(config.server_url, "", allowed)
                ensure_network_permission(config.server_url)
                if config.ingest_token:
                    message = f"{check_connection(config.server_url, config.ingest_token, allow_insecure_http=allowed)}."
                else:
                    version = check_server(config.server_url, allow_insecure_http=allowed)
                    message = f"Connected to PrintShare {version}. Next, add your ingest token in this plugin's settings."
            except Exception as exc:
                return _orca.ExecutionResult.failure(_orca.PluginResult.RecoverableError, _explain(exc, config))
            return _orca.ExecutionResult.success(message)

    class PrintShareManualShare(_orca.script.ScriptPluginCapabilityBase):
        def get_name(self):
            return CAP_MANUAL_NAME

        def has_config_ui(self):
            return True

        def get_config_ui(self):
            return _MANUAL_PAGE

        def execute(self):
            listener = _listener
            if listener is None or listener.share is None:
                return _orca.ExecutionResult.failure(
                    _orca.PluginResult.RecoverableError, "PrintShare is still loading. Try again in a moment."
                )
            config = listener.load_config()
            if not config.enabled:
                return _orca.ExecutionResult.skipped("PrintShare is turned off in its settings.")
            try:
                return _orca.ExecutionResult.success(listener.share.share_now())
            except Exception as exc:
                _log(f"Manual share failed: {type(exc).__name__}: {exc}")
                return _orca.ExecutionResult.failure(_orca.PluginResult.RecoverableError, _explain(exc, config))

    _temp_root: Path | None = None

    @_orca.plugin
    class PrintSharePackage(_orca.base):
        def register_capabilities(self):
            global _temp_root
            _temp_root = _orca_temp_root()
            _orca.request_permissions(
                # OrcaSlicer's own temporary folder, where it puts sliced plates and sent prints.
                fs_read=[f"{_temp_root}/*"],
                # Saved settings can't be read yet here, so a self-hosted server is asked for on first use.
                network=[DEFAULT_SERVER],
                threading=True,
            )
            _orca.register_capability(PrintShareAutoShare)
            _orca.register_capability(PrintShareManualShare)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="printshare_plugin.py", description="Share a sliced print to PrintShare.")
    parser.add_argument("file", nargs="?", type=Path, help="a .gcode.3mf, .3mf or .gcode file")
    parser.add_argument("--server", default=os.environ.get("PRINTSHARE_SERVER", DEFAULT_SERVER), help="server URL (or set PRINTSHARE_SERVER)")
    parser.add_argument("--token", default=os.environ.get("PRINTSHARE_TOKEN", ""), help="ingest token or webhook URL (or set PRINTSHARE_TOKEN)")
    parser.add_argument("--caption", default=DEFAULTS["caption_template"], help="caption; may use {printer}, {title}, {filament}, {weight}, {duration}")
    parser.add_argument("--title", help="post title (default: the plate, project or file name)")
    parser.add_argument("--plate", type=int, help="plate number to share (default: the first sliced plate)")
    parser.add_argument("--no-preview", action="store_true", help="leave out the plate picture")
    parser.add_argument("--repost", action="store_true", help="make a new post even if this file was shared before")
    parser.add_argument("--dry-run", action="store_true", help="print the post instead of sending it")
    parser.add_argument("--test-connection", action="store_true", help="check the server and your token, then exit")
    args = parser.parse_args(argv)

    config = Config.from_mapping(
        {
            "server_url": args.server,
            "ingest_token": args.token,
            "caption_template": args.caption,
            "include_plate_preview": not args.no_preview,
            "dry_run": args.dry_run,
        }
    )
    if not args.test_connection and args.file is None:
        parser.error("a file is required unless you use --test-connection")
    try:
        if args.test_connection:
            if config.ingest_token:
                print(check_connection(config.server_url, config.ingest_token, allow_insecure_http=config.allow_insecure_http))
            else:
                version = check_server(config.server_url, allow_insecure_http=config.allow_insecure_http)
                print(f"Connected to PrintShare {version} at {config.server_url}. Add --token to check your token too.")
            return 0
        info = read_print(args.file, args.plate, strict=True)
        info.title = clean_title(args.title) or info.title or clean_title(args.file.name)
        preview = info.preview if config.include_plate_preview else None
        moment = time.time_ns() if args.repost else None
        payload = build_payload(info, config.caption_template, event_id("cli", info.printer, info.fingerprint or "", moment))
        if config.dry_run:
            print(json.dumps({"payload": payload, "previewBytes": len(preview or b"")}, indent=2, ensure_ascii=False))
            return 0
        post = upload(config, payload, preview)
    except (ShareError, OSError) as exc:
        print(f"printshare: {exc}", file=sys.stderr)
        return 1
    print(f"Shared '{payload['title']}' ({post.get('id', 'no id returned')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

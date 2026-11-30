# Saves a bought listing as an item in FlipTrack (the user's Expo/Supabase
# reselling app). Signs in as the user with the app's public anon key, so
# Supabase's row-level security applies exactly as in the app.
# Credentials live in credentials.json → "fliptrack":
#   {"supabase_url": "...", "anon_key": "...", "email": "...", "password": "..."}
import logging
import random
import re
import threading
import time
from datetime import date
from typing import Optional

import requests

logger = logging.getLogger(__name__)

PHOTO_BUCKET = "item-photos"
DEFAULT_CONDITION = 2  # "Gut"
CONDITION_LABELS = {1: "Sehr gut", 2: "Gut", 3: "Befriedigend", 4: "Ausreichend", 5: "Mangelhaft", 6: "Ungenügend"}

_session_lock = threading.Lock()
_session: dict = {}  # access_token, refresh_token, user_id, expires_at


class FlipTrackError(Exception):
    pass


def _auth_request(cfg: dict, grant_type: str, body: dict) -> dict:
    r = requests.post(
        f"{cfg['supabase_url'].rstrip('/')}/auth/v1/token?grant_type={grant_type}",
        headers={"apikey": cfg["anon_key"]},
        json=body,
        timeout=20,
    )
    if r.status_code != 200:
        raise FlipTrackError(f"Login fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    data = r.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "user_id": data["user"]["id"],
        "expires_at": time.time() + data.get("expires_in", 3600) - 60,
    }


# Returns (access_token, user_id), signing in or refreshing the session when needed.
def _login(cfg: dict) -> tuple[str, str]:
    missing = [k for k in ("supabase_url", "anon_key", "email", "password") if not cfg.get(k)]
    if missing:
        raise FlipTrackError(f"FlipTrack-Zugang unvollständig in credentials.json: {', '.join(missing)}")
    with _session_lock:
        if _session and time.time() < _session["expires_at"]:
            return _session["access_token"], _session["user_id"]
        new = None
        if _session.get("refresh_token"):
            try:
                new = _auth_request(cfg, "refresh_token", {"refresh_token": _session["refresh_token"]})
            except FlipTrackError:
                new = None
        if new is None:
            new = _auth_request(cfg, "password", {"email": cfg["email"], "password": cfg["password"]})
        _session.clear()
        _session.update(new)
        return _session["access_token"], _session["user_id"]


def _headers(cfg: dict, token: str) -> dict:
    return {"apikey": cfg["anon_key"], "Authorization": f"Bearer {token}"}


# Storage size from title/description: "128GB", "256 GB", "1TB". RAM ("8GB RAM") doesn't count.
_STORAGE_RE = re.compile(r"(?<![\d.,])(32|64|128|256|512|1|2)\s?(gb|tb)\b(?!\s*(?:ram|arbeitsspeicher))", re.IGNORECASE)


def storage_of(text: str) -> str:
    for m in _STORAGE_RE.finditer(text):
        size, unit = m.group(1), m.group(2).upper()
        if (unit == "TB") == (size in ("1", "2")):
            return f"{size} {unit}"
    return ""


# Parses the arguments of a "fliptrack" reply: numbers 1-6 are the condition,
# larger numbers the price paid. "fliptrack 140 3" → (140.0, 3), "fliptrack" → (None, None).
def parse_args(text: str) -> tuple[Optional[float], Optional[int]]:
    price, condition = None, None
    for tok in re.findall(r"\d+(?:[.,]\d{1,2})?", text):
        value = float(tok.replace(",", "."))
        if value.is_integer() and 1 <= value <= 6 and condition is None:
            condition = int(value)
        elif price is None:
            price = value
    return price, condition


def _already_saved(cfg: dict, token: str, url: str) -> Optional[dict]:
    r = requests.get(
        f"{cfg['supabase_url'].rstrip('/')}/rest/v1/items",
        headers=_headers(cfg, token),
        params={"select": "id,model,purchase_price", "purchase_listing_url": f"eq.{url}"},
        timeout=20,
    )
    if r.status_code != 200:
        raise FlipTrackError(f"Abfrage fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    rows = r.json()
    return rows[0] if rows else None


# Uploads JPEG bytes to the user's folder in the item-photos bucket; returns the public URL.
def _upload_photo(cfg: dict, token: str, user_id: str, image: bytes) -> str:
    path = f"{user_id}/{int(time.time() * 1000)}-{random.randint(0, 999999)}.jpg"
    base = cfg["supabase_url"].rstrip("/")
    r = requests.post(
        f"{base}/storage/v1/object/{PHOTO_BUCKET}/{path}",
        headers={**_headers(cfg, token), "Content-Type": "image/jpeg", "x-upsert": "false"},
        data=image,
        timeout=30,
    )
    if r.status_code not in (200, 201):
        raise FlipTrackError(f"Foto-Upload fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    return f"{base}/storage/v1/object/public/{PHOTO_BUCKET}/{path}"


# Creates the FlipTrack item. listing: {"title", "url", "search_name", "notes"};
# image: JPEG bytes or None. Returns ("created" | "exists", item dict).
def save_item(
    cfg: dict, listing: dict, price: float, condition: int, image: Optional[bytes] = None
) -> tuple[str, dict]:
    token, user_id = _login(cfg)
    url = listing.get("url", "")
    if url:
        existing = _already_saved(cfg, token, url)
        if existing:
            return "exists", existing

    search = listing.get("search_name") or listing.get("title", "")
    is_phone = not re.search(r"raspberry", search, re.IGNORECASE)
    attributes = {}
    if is_phone:
        storage = storage_of(listing.get("title", "")) or storage_of(listing.get("notes", ""))
        if storage:
            attributes["speicher"] = storage

    photos = []
    if image:
        try:
            photos.append(_upload_photo(cfg, token, user_id, image))
        except (FlipTrackError, requests.RequestException) as exc:
            logger.warning(f"FlipTrack photo upload failed, saving without photo: {exc}")

    item = {
        "user_id": user_id,
        "category": "smartphones" if is_phone else "elektronik",
        "model": search,
        "attributes": attributes,
        "condition": condition,
        "purchase_date": date.today().isoformat(),
        "purchase_price": round(price, 2),
        "source": "Kleinanzeigen",
        "purchase_listing_url": url or None,
        "notes": listing.get("notes") or None,
        "status": "lager",
        "photos": photos,
    }
    r = requests.post(
        f"{cfg['supabase_url'].rstrip('/')}/rest/v1/items",
        headers={**_headers(cfg, token), "Prefer": "return=representation"},
        json=item,
        timeout=20,
    )
    if r.status_code not in (200, 201):
        raise FlipTrackError(f"Speichern fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    return "created", r.json()[0]

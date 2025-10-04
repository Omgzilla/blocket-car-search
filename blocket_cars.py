#!/usr/bin/env python3
"""
Scrape Blocket car listings using the community blocket_api and export
structured CSV/JSONL with feature and trim detection.

Usage example:
  python blocket_cars.py \
    --make volvo \
    --model v60 \
    --year-min 2016 \
    --price-max 220000 \
    --pages 10 \
    --outfile output/v60_results.csv \
    --jsonl output/v60_raw.jsonl

Notes:
- This script expects the Python package `blocket_api` to be installed and
  importable in your environment. Because the API surface can vary between
  community versions, the adapter tries several likely search functions and
  signature variants. If it cannot find a compatible entrypoint, it will
  show a clear error with guidance to adjust the adapter.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import inspect
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
import urllib.parse
import httpx
import importlib
import pkgutil


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, **kwargs)


def ensure_dir_for_file(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.exists(d):
        os.makedirs(d, exist_ok=True)


# --------------------------- Text normalization ---------------------------- #

_SWEDISH_CHARS = "åäöÅÄÖ"


def normalize_text(s: str) -> str:
    if not s:
        return ""
    # Lowercase, keep letters/digits incl. Swedish chars, normalize whitespace
    s = s.lower()
    # Replace non-word except Swedish letters with space
    s = re.sub(fr"[^0-9a-z{_SWEDISH_CHARS}]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def tokenize(s: str) -> List[str]:
    if not s:
        return []
    s = normalize_text(s)
    if not s:
        return []
    return s.split()


def make_ngrams(tokens: List[str], n: int) -> List[str]:
    if n <= 1:
        return tokens[:]
    return [" ".join(tokens[i : i + n]) for i in range(0, max(0, len(tokens) - n + 1))]


# ------------------------------- Flattening -------------------------------- #

def flatten(obj: Any, prefix: str = "", sep: str = ".") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}{sep}{k}" if prefix else str(k)
            out.update(flatten(v, key, sep=sep))
    elif isinstance(obj, list):
        # Store lists as JSON strings to keep structure
        out[prefix] = json.dumps(obj, ensure_ascii=False)
    else:
        out[prefix] = obj
    return out


def get_first(flat: Dict[str, Any], candidate_keys: List[str]) -> Optional[Any]:
    for k in candidate_keys:
        if k in flat and flat[k] not in (None, ""):
            return flat[k]
    return None


def find_first_key_contains(flat: Dict[str, Any], substrs: List[str]) -> Optional[Tuple[str, Any]]:
    for k, v in flat.items():
        key_l = k.lower()
        if all(s in key_l for s in substrs):
            if v not in (None, ""):
                return k, v
    return None


# ------------------------------ Value mappers ------------------------------- #

_MAKE_CANON = {
    "audi": "Audi",
    "bmw": "BMW",
    "chevrolet": "Chevrolet",
    "citroen": "Citroën",
    "citroën": "Citroën",
    "ford": "Ford",
    "honda": "Honda",
    "hyundai": "Hyundai",
    "kia": "Kia",
    "mazda": "Mazda",
    "mercedes": "Mercedes-Benz",
    "mercedes-benz": "Mercedes-Benz",
    "nissan": "Nissan",
    "opel": "Opel",
    "peugeot": "Peugeot",
    "renault": "Renault",
    "saab": "Saab",
    "skoda": "Skoda",
    "subaru": "Subaru",
    "toyota": "Toyota",
    "vw": "Volkswagen",
    "volkswagen": "Volkswagen",
    "volvo": "Volvo",
}


def map_make(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = normalize_text(value)
    return _MAKE_CANON.get(v, value.title())


def map_fuel(values: Optional[str | List[str]]) -> Optional[List[str]]:
    if values is None:
        return None
    if isinstance(values, str):
        items = re.split(r"[,/|]", values)
    else:
        items = list(values)
    out: List[str] = []
    for it in items:
        t = normalize_text(str(it))
        if not t:
            continue
        if t in ("diesel",):
            out.append("Diesel")
        elif t in ("bensin", "petrol", "gasoline", "gasolin", "gas"):
            out.append("Bensin")
        elif t in ("el", "electric", "ev"):
            out.append("El")
        elif t in ("hybrid", "miljobransle hybrid", "miljobransle hybrid", "miljöbränsle hybrid"):
            out.append("Miljöbränsle/Hybrid")
    return out or None


def map_gearbox(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    t = normalize_text(value)
    if t in ("automat", "automatic", "auto"):
        return "Automat"
    if t in ("manuell", "manual", "man", "stick"):
        return "Manuell"
    return None


def map_models(values: Optional[str | List[str]]) -> Optional[List[str]]:
    if values is None:
        return None
    # Normalize to a flat list of string tokens; split on commas/pipes/slashes only
    # Keep spaces within a single model name (e.g., "V40 Cross Country").
    raw_items: List[str]
    if isinstance(values, str):
        raw_items = [values]
    else:
        raw_items = list(values)

    items: List[str] = []
    for it in raw_items:
        s = str(it).strip()
        if not s:
            continue
        # Split only on comma/pipe/slash; do NOT split on spaces
        parts = re.split(r"[,|/]+", s) if ("," in s or "|" in s or "/" in s) else [s]
        for p in parts:
            p = p.strip()
            if p:
                items.append(p)

    out: List[str] = []
    seen = set()
    for it in items:
        s = str(it).strip()
        if not s:
            continue
        # Preserve user-provided case/spaces (API seems to accept human names)
        norm = s
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out or None


def map_chassi(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    t = normalize_text(value)
    if t in ("kombi", "kombikupé", "kombikupe", "kombikupe", "kombikupee"):
        return "Kombi"
    if t in ("suv",):
        return "SUV"
    if t in ("sedan",):
        return "Sedan"
    if t in ("halvkombi", "halv kombi", "halv-kombi", "halvkomb"):
        return "Halvkombi"
    if t in ("coupe", "coupé", "coupee"):
        return "Coupé"
    if t in ("cab", "cabriolet", "cabrio", "cabriolet"):
        return "Cab"
    if t in ("familjebuss", "mpv", "minivan", "mini van"):
        return "Familjebuss"
    if t in ("yrkesfordon", "van", "skåp", "skap", "transport"):
        return "Yrkesfordon"
    return None


def map_seller_type(values: Optional[List[str] | str]) -> Optional[List[str]]:
    if values is None:
        return None
    if isinstance(values, str):
        items = re.split(r"[,|]", values)
    else:
        items = list(values)
    out: List[str] = []
    for it in items:
        t = normalize_text(str(it))
        if t in ("foretag", "företag", "company", "dealer", "firma"):
            out.append("Företag")
        elif t in ("privat", "private"):
            out.append("Privat")
    return out or None


def map_drivetrain(values: Optional[List[str] | str]) -> Optional[List[str]]:
    if values is None:
        return None
    if isinstance(values, str):
        items = re.split(r"[,|]", values)
    else:
        items = list(values)
    out: List[str] = []
    for it in items:
        t = normalize_text(str(it))
        if t in ("tva hjulsdriven", "tvahjulsdriven", "2wd", "two wheel", "tvahjul"):
            out.append("Tvåhjulsdriven")
        elif t in ("fyrhjulsdriven", "4wd", "awd", "4x4", "four wheel"):
            out.append("Fyrhjulsdriven")
        elif t in ("framhjulsdriven", "fwd"):
            out.append("Framhjulsdriven")
        elif t in ("bakhjulsdriven", "rwd"):
            out.append("Bakhjulsdriven")
    return out or None


def map_ownership_type(values: Optional[List[str] | str]) -> Optional[List[str]]:
    if values is None:
        return None
    if isinstance(values, str):
        items = re.split(r"[,|]", values)
    else:
        items = list(values)
    out: List[str] = []
    for it in items:
        t = normalize_text(str(it))
        if t in ("kopa", "köpa", "kop", "purchase", "buy"):
            out.append("Köpa")
        elif t in ("leasing", "lease", "leasa"):
            out.append("Leasing")
        elif t in ("privatleasing", "private leasing"):
            out.append("Privatleasing")
    return out or None


_REGION_MAP = {
    "stockholm": "Stockholm",
    "uppsala": "Uppsala",
    "sodermanland": "Södermanland",
    "södermanland": "Södermanland",
    "ostergotland": "Östergötland",
    "östergötland": "Östergötland",
    "jonkoping": "Jönköping",
    "jönköping": "Jönköping",
    "kronoberg": "Kronoberg",
    "kalmar": "Kalmar",
    "gotland": "Gotland",
    "blekinge": "Blekinge",
    "skane": "Skåne",
    "skåne": "Skåne",
    "halland": "Halland",
    "vastra gotaland": "Västra Götaland",
    "västra götaland": "Västra Götaland",
    "goteborg": "Göteborg",
    "göteborg": "Göteborg",
    "varmland": "Värmland",
    "värmland": "Värmland",
    "orebro": "Örebro",
    "örebro": "Örebro",
    "vastmanland": "Västmanland",
    "västmanland": "Västmanland",
    "dalarna": "Dalarna",
    "gavleborg": "Gävleborg",
    "gävleborg": "Gävleborg",
    "vasternorrland": "Västernorrland",
    "västernorrland": "Västernorrland",
    "jamtland": "Jämtland",
    "jämtland": "Jämtland",
    "vasterbotten": "Västerbotten",
    "västerbotten": "Västerbotten",
    "norrbotten": "Norrbotten",
    "skaraborg": "Skaraborg",
    "alvsborg": "Älvsborg",
    "älvsborg": "Älvsborg",
}


def map_region(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = normalize_text(value)
    return _REGION_MAP.get(v, value.title())


# ------------------------------ Feature config ----------------------------- #

FEATURES: Dict[str, List[str]] = {
    # Connectivity
    "bluetooth": ["bluetooth", "blåtand", "bla tand", "blue tooth"],

    # Access/Keyless
    "keyless": [
        "keyless",
        "nyckellös",
        "nyckelfri",
        "nyckelfritt",
        "nyckelfria",
        "keyless go",
        "keyless entry",
        "keyless start",
        "keyless open",
        "comfort access",
    ],

    # Driving aids
    "adaptive_cruise": [
        "adaptiv farthållare",
        "adaptive cruise",
        "pilot assist",
    ],
    "cruise": ["farthållare", "fart hållare", "cruise control", "tempomat"],

    # Parking/Camera
    "backup_camera": [
        "backkamera",
        "back kamera",
        "back camera",
        "kamera bak",
        "bak kamera",
        "rear view camera",
    ],
    "parking_sensors": [
        "parkeringssensor",
        "parkeringssensorer",
        "parkeringshjälp",
        "parkeringsassistans",
        "p sensor",
        "p-sensor",
        "parkering sensor",
        "park assist",
        "parkassist",
        "park pilot",
        "parkpilot",
        "pdc",
        "fram och bak",
        "fram/bak",
        "fram bak",
    ],

    # Comfort
    "heated_seats": [
        "sätesvärme",
        "stolvärme",
        "heated seats",
        "satesvarme",
        "sätesvärme fram",
        "sätesvärme bak",
    ],
    "heated_steering_wheel": ["rattvärme", "ratt varme", "heated steering wheel"],
    "climate_auto": ["acc", "klimatanläggning", "automatisk klimatanläggning"],
    "climate_dual_zone": ["acc 2 klimatzoner", "2 zoner", "2-zons", "två zoner"],

    # Smartphone integration
    "apple_carplay": ["carplay", "apple carplay", "apple-carplay", "applecarplay", "car play"],
    "android_auto": ["android auto", "android-auto", "androidauto"],

    # Remote/Start/Heater
    "remote_start": ["fjärrstart", "fjärrstyrd start", "remote start", "fjarrstarta", "fjarrstart"],
    "parking_heater": ["parkeringsvärmare", "parkeringsvarmare", "dieselvärmare", "bränslevärmare", "webasto"],

    # Body/exterior
    "tow_hook": ["dragkrok", "drag krok", "avtagbar dragkrok", "dragkrok (avtagbar)", "dragkrok avtagbar"],
    "roof_rails": ["rails", "takrails", "tak rails"],
    "tinted_windows": ["tonade rutor", "tonade", "privacy glas", "privacy glass"],
    "sunroof": ["taklucka", "glastaklucka", "glastak", "panoramatak"],

    # Wheels/tyres
    "winter_tires": ["vinterhjul", "vinterdäck", "vinter däck", "friktion"],
    "alloy_wheels": ["lättmetallfälgar", "alufälgar", "alloy wheels"],

    # Interior/seating
    "leather": ["klädsel helskinn", "klädsel (helskinn)", "skinnklädsel", "helskinn"],
    "power_seat_driver": ["elstol förare", "elmanövrerat förarsäte", "elstol med minne förare", "el manövrerat förarsäte"],
    "power_seat_passenger": ["elstol passagerare"],
    "isofix": ["isofix", "isofix-fästen bak", "isofix fästen bak"],
    "folding_rear_seats": ["fällbara baksäten", "delbart baksäte"],

    # Safety
    "electronic_parking_brake": ["handbroms (elektronisk)", "elektronisk handbroms"],
    "abs": ["abs-bromsar", "abs"],
    "antisladd": ["antisladd", "antisladdsystem", "esp"],
    "autobrake": ["autobroms"],
    "airbag_driver": ["airbag förare"],
    "airbag_passenger": ["airbag passagerare fram", "airbag passagerare"],
    "airbags_side": ["sidoairbags"],
    "airbags_curtain": ["sidokrockgardiner", "krockgardiner"],
    "brake_assist": ["broms-assistans", "nödbromsassistans"],
    "immobilizer": ["startspärr"],
    "alarm": ["stöldlarm", "larmsystem"],
    "euro_ncap_5": ["euro ncap 5"],
    "blind_spot": ["blis", "döda vinkel varnare", "blind spot"],

    # Convenience
    "usb": ["usb-uttag", "usb uttag", "usb"],
    "aux_in": ["aux-ingång", "aux ingång", "aux"],
    "auto_dimming_mirror": ["avbländande innerbackspegel"],
    "child_lock": ["barnlås", "barn las"],
    "central_lock_remote": ["centrallås (fjärrstyrt)", "centrallås fjärrstyrt"],
    "power_windows": ["elhissar", "el hissar", "el fönsterhissar", "el fönster", "el fönsterhissar fram och bak"],
    "power_fold_mirrors": ["elinfällbara sidospeglar", "el infällbara sidospeglar"],
    "heated_mirrors": ["eluppvärmda sidospeglar", "uppvärmda sidospeglar"],
    "speed_limiter": ["fartbegränsare"],
    "trip_computer": ["färddator"],
    "gps_nav": ["gps", "navigation", "navi"],
    "reading_lamp": ["läslampa"],
    "multifunction_wheel": ["multifunktionsratt"],
    "rain_sensor": ["regnsensor"],
    "power_steering": ["servostyrning"],
    "vanity_mirror": ["sminkspegel"],
    "start_stop": ["start-/stoppfunktion", "start stopp", "start-stopp"],
    "swedish_sold": ["svensksåld", "svensk såld"],

    # Audio
    "premium_audio": ["harman/kardon", "harman kardon", "harman kard", "hk ljudsystem"],

    # OEM services
    "volvo_on_call": ["volvo on call", "voc"],

    # Drivetrain flag (informational; also filtered elsewhere)
    "awd_4wd": ["fyrhjulsdrift", "4wd", "awd", "4x4"],
    "two_wd": ["tvåhjulsdrift", "2wd"],
}

# Swedish display labels for features
FEATURE_LABEL_SV: Dict[str, str] = {
    "bluetooth": "Bluetooth",
    "keyless": "Keyless",
    "adaptive_cruise": "Adaptiv farthållare",
    "cruise": "Farthållare",
    "backup_camera": "Backkamera",
    "parking_sensors": "Parkeringssensorer",
    "heated_seats": "Sätesvärme",
    "heated_steering_wheel": "Rattvärme",
    "climate_auto": "Klimatanläggning (ACC)",
    "climate_dual_zone": "Klimat 2 zoner",
    "apple_carplay": "Apple CarPlay",
    "android_auto": "Android Auto",
    "remote_start": "Fjärrstart",
    "parking_heater": "Parkeringsvärmare",
    "tow_hook": "Dragkrok",
    "roof_rails": "Rails",
    "tinted_windows": "Tonade rutor",
    "sunroof": "Taklucka",
    "winter_tires": "Vinterhjul",
    "alloy_wheels": "Lättmetallfälgar",
    "leather": "Skinnklädsel",
    "power_seat_driver": "Elstol förare",
    "power_seat_passenger": "Elstol passagerare",
    "isofix": "ISOFIX",
    "folding_rear_seats": "Fällbara baksäten",
    "electronic_parking_brake": "Elektronisk handbroms",
    "abs": "ABS-bromsar",
    "antisladd": "Antisladd",
    "autobrake": "Autobroms",
    "airbag_driver": "Airbag förare",
    "airbag_passenger": "Airbag passagerare",
    "airbags_side": "Sidoairbags",
    "airbags_curtain": "Krockgardiner",
    "brake_assist": "Bromsassistans",
    "immobilizer": "Startspärr",
    "alarm": "Stöldlarm",
    "euro_ncap_5": "Euro NCAP 5",
    "blind_spot": "BLIS",
    "usb": "USB-uttag",
    "aux_in": "AUX-ingång",
    "auto_dimming_mirror": "Avbländande innerbackspegel",
    "child_lock": "Barnlås",
    "central_lock_remote": "Centrallås (fjärrstyrt)",
    "power_windows": "Elhissar",
    "power_fold_mirrors": "Elinfällbara sidospeglar",
    "heated_mirrors": "Eluppvärmda sidospeglar",
    "speed_limiter": "Fartbegränsare",
    "trip_computer": "Färddator",
    "gps_nav": "Navigation",
    "reading_lamp": "Läslampa",
    "multifunction_wheel": "Multifunktionsratt",
    "rain_sensor": "Regnsensor",
    "power_steering": "Servostyrning",
    "vanity_mirror": "Sminkspegel",
    "start_stop": "Start-/stoppfunktion",
    "swedish_sold": "Svensksåld",
    "premium_audio": "Harman/Kardon",
    "volvo_on_call": "Volvo On Call",
    "awd_4wd": "Fyrhjulsdrift",
    "two_wd": "Tvåhjulsdrift",
}


TRIMS_BY_MAKE: Dict[str, List[str]] = {
    # Volvo examples
    "volvo": [
        "momentum",
        "kinetic",
        "summum",
        "inscription",
        "classic",
        "r design",
        "ocean race",
        "polestar",
        "business",
        "edition",
    ],
    # Volkswagen examples
    "volkswagen": ["highline", "comfortline", "trendline", "r line"],
    "vw": ["highline", "comfortline", "trendline", "r line"],
}

GENERIC_TRIMS: List[str] = [
    "sport",
    "sportline",
    "sport edition",
    "premium",
    "executive",
    "exclusive",
    "black edition",
    "limited",
]


def detect_features(text: str) -> Tuple[List[str], Dict[str, int]]:
    norm = normalize_text(text)
    found: List[str] = []
    one_hot: Dict[str, int] = {}
    for feat, patterns in FEATURES.items():
        hit = 0
        for p in patterns:
            p_norm = normalize_text(p)
            if p_norm and p_norm in norm:
                hit = 1
                break
        if hit:
            found.append(feat)
        one_hot[f"feat.{feat}"] = hit
    found.sort()
    return found, one_hot


def detect_trim(make: Optional[str], text: str) -> Optional[str]:
    norm = normalize_text(text)
    candidates: List[str] = []
    if make:
        mk = normalize_text(make)
        for key, trims in TRIMS_BY_MAKE.items():
            if mk == normalize_text(key):
                candidates.extend(trims)
                break
    if not candidates:
        candidates = GENERIC_TRIMS[:]
    for t in candidates:
        t_norm = normalize_text(t)
        if t_norm and t_norm in norm:
            return t_norm
    return None


# ------------------------------- Color detect ------------------------------- #

_COLORS_SV = [
    "svart",
    "vit",
    "grå",
    "gra",
    "blå",
    "bla",
    "röd",
    "rod",
    "silver",
    "brun",
    "grön",
    "gron",
    "gul",
    "orange",
    "lila",
    "beige",
]


def detect_color(text: str) -> str:
    norm = normalize_text(text)
    # broaden matching to handle compounds like mörkgrå, ljusblå
    for c in _COLORS_SV:
        c_norm = normalize_text(c)
        if not c_norm:
            continue
        if c_norm in norm:
            # Map ASCII variants back to proper diacritics when possible
            if c_norm == "gra":
                return "grå"
            if c_norm == "bla":
                return "blå"
            if c_norm == "rod":
                return "röd"
            if c_norm == "gron":
                return "grön"
            return c
    return ""


def extract_color(flat: Dict[str, Any], text: str) -> str:
    # Prefer structured fields if present
    candidates = [
        "car.color",
        "vehicle.color",
        "color",
        "exterior.color",
        "exteriorColor",
        "body.color",
        "bodyColor",
        "paint",
        "paint_color",
        "kulör",
        "kulor",
        "färg",
        "farg",
    ]
    val = get_first(flat, candidates)
    if isinstance(val, (list, dict)):
        val = None
    if val:
        s = str(val).strip()
        s_norm = normalize_text(s)
        # Map English → Swedish and ASCII → diacritics
        mapping = {
            "white": "vit",
            "black": "svart",
            "silver": "silver",
            "grey": "grå",
            "gray": "grå",
            "blue": "blå",
            "red": "röd",
            "green": "grön",
            "brown": "brun",
            "beige": "beige",
            "yellow": "gul",
            "orange": "orange",
            "purple": "lila",
            "gra": "grå",
            "bla": "blå",
            "rod": "röd",
            "gron": "grön",
        }
        if s_norm in mapping:
            return mapping[s_norm]
        # If already Swedish, return original s (keep proper case/diacritics from source)
        if any(sw in s_norm for sw in ["svart","vit","grå","gra","blå","bla","röd","rod","silver","brun","grön","gron","gul","orange","lila","beige"]):
            # Normalize ASCII variants
            if s_norm == "gra":
                return "grå"
            if s_norm == "bla":
                return "blå"
            if s_norm == "rod":
                return "röd"
            if s_norm == "gron":
                return "grön"
            return s
    # Fallback to textual detection
    return detect_color(text)


# ------------------------------ Equipment utils ----------------------------- #

def extract_equipment_labels(raw: Dict[str, Any]) -> List[str]:
    labels: List[str] = []
    try:
        car = raw.get("car") if isinstance(raw, dict) else None
        eq = car.get("equipment") if isinstance(car, dict) else None
        if isinstance(eq, list):
            for item in eq:
                if isinstance(item, dict) and item.get("label"):
                    labels.append(str(item["label"]))
                elif isinstance(item, str):
                    labels.append(item)
    except Exception:
        pass
    # Fallbacks: sometimes equipment labels might be lists under other keys; ignore for now
    return labels


# ------------------------------ Seller parsing ----------------------------- #

ORGNR_PAT = re.compile(r"\b(\d{6}[- ]?\d{4}|\d{10})\b")


def extract_seller_info(flat: Dict[str, Any], text_blob: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}

    # Try common fields
    # type
    seller_type = None
    for key in [
        "advertiser.type",
        "seller.type",
        "dealer.type",
        "company_ad",
        "company",
    ]:
        if key in flat:
            v = str(flat[key]).lower()
            if v in ("company", "dealer", "företag", "firma", "1", "true"):
                seller_type = "company"
            elif v in ("private", "privat", "0", "false"):
                seller_type = "private"
            else:
                # Keep raw value if ambiguous
                seller_type = v
            break
    out["seller.type"] = seller_type or ""

    # name
    name_hit = get_first(
        flat,
        [
            "advertiser.name",
            "seller.name",
            "dealer.name",
            "store.name",
            "company.name",
        ],
    )
    if not name_hit:
        # Sometimes generic keys like "name"
        k = find_first_key_contains(flat, ["advertiser", "name"]) or find_first_key_contains(flat, ["seller", "name"]) or find_first_key_contains(flat, ["dealer", "name"]) or find_first_key_contains(flat, ["store", "name"]) or find_first_key_contains(flat, ["company", "name"])  # noqa: E501
        if k:
            name_hit = k[1]
    out["seller.name"] = name_hit or ""

    # account id
    account_id = get_first(
        flat,
        [
            "advertiser.id",
            "seller.id",
            "dealer.id",
            "store.id",
            "company.id",
            "account_id",
        ],
    )
    out["seller.account_id"] = account_id or ""

    # url
    seller_url = get_first(
        flat,
        [
            "advertiser.url",
            "seller.url",
            "dealer.url",
            "store.url",
            "company.url",
            "storefront_url",
        ],
    )
    out["seller.url"] = seller_url or ""

    # org number (try from any relevant text fields + provided blob)
    text_to_scan = " ".join(
        str(get_first(flat, [
            "advertiser.description",
            "seller.description",
            "dealer.description",
            "company.description",
        ])
            or "")
        for _ in [0]
    ) + " " + (text_blob or "")

    m = ORGNR_PAT.search(text_to_scan)
    out["seller.orgnr"] = m.group(0) if m else ""

    # Rough fallback if nothing indicated
    if not out["seller.type"]:
        # Heuristic: presence of company name-like tokens
        name_norm = normalize_text(str(out["seller.name"]))
        if any(tok in name_norm for tok in ["ab", "as", "bil", "motor", "auto", "verkstad", "firma", "company", "aktiebolag"]):
            out["seller.type"] = "company"
        else:
            out["seller.type"] = "private"

    return out


# --------------------------- Blocket API adapter --------------------------- #


class BlocketAdapter:
    def __init__(self, debug: bool = False) -> None:
        try:
            import blocket_api as ba  # type: ignore
        except Exception as e:  # pragma: no cover - environment-dependent
            raise RuntimeError(
                "Could not import 'blocket_api'. Please install it (e.g., pip install blocket_api)."
            ) from e
        self.ba = ba
        self.debug = debug
        self.search_func = self._find_search_func()
        self._last_call_info: Dict[str, Any] = {}
        # URLs for manual calls
        try:
            from blocket_api.blocket import BASE_URL as BA_BASE_URL, SITE_URL as BA_SITE_URL  # type: ignore
        except Exception:
            BA_BASE_URL, BA_SITE_URL = "https://api.blocket.se", "https://www.blocket.se"
        self._base_url = BA_BASE_URL
        self._site_url = BA_SITE_URL
        self._token: Optional[str] = None
        self._last_result_json: Optional[Dict[str, Any]] = None

    def _find_search_func(self):
        # Allow explicit override via env var path, e.g.:
        #   BLOCKET_API_FUNC=blocket_api.api.motor_search
        override = os.environ.get("BLOCKET_API_FUNC")
        if override:
            try:
                func = self._resolve_dotted_callable(override)
                eprint(f"Using blocket_api entrypoint from env: {override}")
                return func
            except Exception as e:
                eprint(f"Failed to load BLOCKET_API_FUNC={override}: {e}")

        # Try common entry points directly on the package
        direct_candidates = [
            "motor_search",
            "search_listings",
            "search",
            "listings",
            "get_listings",
            "get_ads",
        ]
        for name in direct_candidates:
            f = getattr(self.ba, name, None)
            if callable(f):
                eprint(f"Using blocket_api entrypoint: {name}()")
                return f

        # Explore nested modules/classes for relevant callables
        discovered: List[Tuple[str, Any]] = []
        for name, func in self._discover_callables_in_module(self.ba, prefix="blocket_api"):
            discovered.append((name, func))
            # Prefer functions with explicit hints first
            lname = name.lower()
            if ("motor" in lname or "car" in lname or "vehicle" in lname) and (
                "search" in lname or "list" in lname or "ads" in lname
            ):
                eprint(f"Using blocket_api discovered entrypoint: {name}()")
                return func
        # Fallback: anything with search/list in name
        for name, func in discovered:
            lname = name.lower()
            if "search" in lname or "list" in lname or "ads" in lname:
                eprint(f"Using blocket_api discovered entrypoint: {name}()")
                return func

        # Nothing found — provide helpful message with hints
        raise RuntimeError(
            "Could not find a 'search' function in blocket_api.\n"
            "Try setting env BLOCKET_API_FUNC to a dotted path (e.g., blocket_api.api.search_listings).\n"
            "Alternatively, adjust BlocketAdapter._find_search_func() to your installed library."
        )

    def _resolve_dotted_callable(self, dotted: str):
        parts = dotted.split(".")
        mod = importlib.import_module(parts[0])
        obj: Any = mod
        for p in parts[1:]:
            if inspect.isclass(obj) and hasattr(obj, p) and callable(getattr(obj, p)):
                # Method on class — try to instantiate class (no-arg)
                try:
                    inst = obj()
                    obj = getattr(inst, p)
                    continue
                except Exception:
                    # Fallback to attribute (may be @classmethod/@staticmethod)
                    obj = getattr(obj, p)
                    continue
            obj = getattr(obj, p)
        if not callable(obj):
            raise TypeError(f"Resolved object is not callable: {dotted}")
        return obj

    def _discover_callables_in_module(self, module: Any, prefix: str = "") -> Iterator[Tuple[str, Any]]:
        # Inspect module-level callables
        for attr in dir(module):
            if attr.startswith("__"):
                continue
            try:
                val = getattr(module, attr)
            except Exception:
                continue
            name = f"{prefix}.{attr}" if prefix else attr
            if callable(val) and any(k in attr.lower() for k in ["search", "list", "ads", "motor"]):
                yield name, val
            # Inspect classes for methods
            if inspect.isclass(val):
                for m in dir(val):
                    if m.startswith("__"):
                        continue
                    if any(k in m.lower() for k in ["search", "list", "ads", "motor"]):
                        try:
                            inst = val()
                            bound = getattr(inst, m)
                            if callable(bound):
                                yield f"{name}.{m}", bound
                        except Exception:
                            # Try unbound (e.g., @classmethod)
                            meth = getattr(val, m, None)
                            if callable(meth):
                                yield f"{name}.{m}", meth
            # Recurse into submodules if available
            if inspect.ismodule(val) and getattr(val, "__package__", None):
                sub_prefix = name
                for sub_name, sub_func in self._discover_callables_in_module(val, prefix=sub_prefix):
                    yield sub_name, sub_func

        # Try walking package submodules (if this is a package)
        pkg_path = getattr(module, "__path__", None)
        if pkg_path:
            for m in pkgutil.walk_packages(pkg_path, module.__name__ + "."):
                mod_name = m.name
                try:
                    sub = importlib.import_module(mod_name)
                except Exception:
                    continue
                for sub_name, sub_func in self._discover_callables_in_module(sub, prefix=mod_name):
                    yield sub_name, sub_func

    def _ensure_public_token(self) -> str:
        if self._token:
            return self._token
        # Mimic public_token decorator to fetch bearer token
        url = f"{self._site_url}/api/adout-api-route/refresh-token-and-validate-session"
        resp = httpx.get(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"})
        resp.raise_for_status()
        tok = resp.json().get("bearerToken")
        if not tok:
            raise RuntimeError("Failed to obtain Blocket bearer token")
        self._token = tok
        if self.debug:
            eprint("[blocket] fetched public token")
        return tok

    def _manual_car_search(self, page: int, filters: List[Dict[str, Any]]) -> Any:
        token = self._ensure_public_token()
        # Build filter query: filter=<json>&filter=<json>&...
        parts: List[str] = []
        for f in filters:
            # Convert to the expected JSON-ish string then URL-encode
            f_json = json.dumps(f, ensure_ascii=False)
            parts.append("filter=" + urllib.parse.quote(f_json))
        filters_str = "&".join(parts)
        url = f"{self._base_url}/motor-search-service/v4/search/car?{filters_str}&page={page}"
        if self.debug:
            eprint("[blocket] manual car search url:", url)
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Authorization": f"Bearer {token}",
        }
        resp = httpx.get(url, headers=headers)
        try:
            resp.raise_for_status()
        except Exception as e:
            if self.debug:
                eprint("[blocket] manual search HTTP error:", resp.status_code, resp.text[:500])
            raise
        js = resp.json()
        self._last_result_json = js
        return js

    def get_ad_by_id_json(self, ad_id: str | int) -> Dict[str, Any]:
        token = self._ensure_public_token()
        url = f"{self._base_url}/search_bff/v2/content/{ad_id}"
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Authorization": f"Bearer {token}",
        }
        if self.debug:
            eprint(f"[blocket] GET ad by id: {ad_id}")
        resp = httpx.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()

    def _call_with_signature(self, func, params: Dict[str, Any]) -> Any:
        sig = None
        try:
            sig = inspect.signature(func)
        except Exception:
            # Best effort: pass params as-is
            return func(**params)

        accepted = {k for k in sig.parameters.keys() if k != "self"}
        # Provide synonyms for common parameters
        remapped: Dict[str, Any] = {}

        def put_if(name: str, *alts: str) -> None:
            for key in (name, *alts):
                if key in accepted and name in params:
                    remapped[key] = params[name]
                    return

        # straightforward
        for k in list(params.keys()):
            if k in accepted:
                remapped[k] = params[k]

        # synonyms
        put_if("page", "page_num", "page_number", "p")
        put_if("query", "q", "keywords")
        put_if("price_min", "min_price")
        put_if("price_max", "max_price")
        put_if("year_min", "min_year")
        put_if("year_max", "max_year")
        put_if("mileage_min", "min_mileage", "milage_min", "odometer_min")
        put_if("mileage_max", "max_mileage", "milage_max", "odometer_max")
        put_if("make", "brand", "manufacturer")
        put_if("model", "variant")
        put_if("region", "county", "region_id")
        put_if("category", "cat")
        put_if("limit", "page_size", "pagesize", "size")
        put_if("offset", "start")

        # category hint if accepted
        if "category" in accepted and "category" not in remapped:
            # Swedish category name most likely
            remapped["category"] = params.get("category", "bilar")
        
        # Special handling for BlocketAPI.motor_search style signature
        # Convert to expected list/tuple types and canonical values
        if "make" in accepted and ("modelYear" in accepted or "price" in accepted or "milage" in accepted):
            # Make must be a list of canonical makes
            if "make" in remapped:
                mk = remapped.get("make")
                if isinstance(mk, str):
                    cm = map_make(mk)
                    remapped["make"] = [cm] if cm else []
                elif isinstance(mk, list):
                    remapped["make"] = [m for m in (map_make(x) for x in mk) if m]
            else:
                # If not provided, avoid calling this signature (it requires make)
                pass

            # Fuel: expects list of options
            if "fuel" in remapped:
                fuels = map_fuel(remapped.get("fuel"))
                if fuels:
                    remapped["fuel"] = fuels
                else:
                    remapped.pop("fuel", None)

            # Gearbox: single option
            if "gearbox" in remapped:
                gb = map_gearbox(remapped.get("gearbox"))
                if gb:
                    remapped["gearbox"] = gb
                else:
                    remapped.pop("gearbox", None)

            # Range parameters
            ymin = params.get("year_min")
            ymax = params.get("year_max")
            if (ymin is not None or ymax is not None) and "modelYear" in accepted:
                if ymin is not None and ymax is not None:
                    start, end = int(ymin), int(ymax)
                elif ymin is not None:
                    start, end = int(ymin), 9999
                else:
                    start, end = 0, int(ymax)
                remapped["modelYear"] = (start, end)

            pmin = params.get("price_min")
            pmax = params.get("price_max")
            if (pmin is not None or pmax is not None) and "price" in accepted:
                start = int(pmin) if pmin is not None else 0
                end = int(pmax) if pmax is not None else 10**9
                remapped["price"] = (start, end)

            mmin = params.get("mileage_min")
            mmax = params.get("mileage_max")
            if (mmin is not None or mmax is not None) and "milage" in accepted:
                start = int(mmin) if mmin is not None else 0
                end = int(mmax) if mmax is not None else 10**9
                remapped["milage"] = (start, end)

        # store for later inspection
        self._last_call_info = {"accepted": sorted(accepted), "remapped": dict(remapped)}

        if self.debug:
            eprint("[blocket] accepted params:", sorted(accepted))
            eprint("[blocket] call remapped:", {k: (v if k not in {"filters","filter"} else v) for k, v in remapped.items()})

        return func(**remapped)

    def accepts(self, name: str) -> bool:
        acc = self._last_call_info.get("accepted", [])
        return name in acc

    def last_total_pages(self) -> Optional[int]:
        js = self._last_result_json
        if isinstance(js, dict):
            v = js.get("pages")
            if isinstance(v, int):
                return v
            data = js.get("data") if js else None
            if isinstance(data, dict):
                v2 = data.get("pages")
                if isinstance(v2, int):
                    return v2
        return None

    def _extract_listings_from_result(self, result: Any) -> List[Dict[str, Any]]:
        # Many shapes possible. Try common patterns.
        if result is None:
            return []
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            for key in ["results", "listings", "items", "ads", "docs"]:
                v = result.get(key)
                if isinstance(v, list):
                    return v
            # Blocket motor search returns 'cars'
            cars = result.get("cars")
            if isinstance(cars, list):
                return cars
            # Nested data containers
            data = result.get("data")
            if isinstance(data, dict):
                for key in ["results", "listings", "items", "ads", "docs"]:
                    v = data.get(key)
                    if isinstance(v, list):
                        return v
                cars = data.get("cars")
                if isinstance(cars, list):
                    return cars
        # Best effort: single listing?
        if isinstance(result, dict):
            return [result]
        return []

    def motor_search(
        self,
        *,
        make: Optional[str] = None,
        model: Optional[List[str] | str] = None,
        models: Optional[List[str]] = None,
        year_min: Optional[int] = None,
        year_max: Optional[int] = None,
        price_min: Optional[int] = None,
        price_max: Optional[int] = None,
        mileage_min: Optional[int] = None,
        mileage_max: Optional[int] = None,
        gearbox: Optional[str] = None,
        fuel: Optional[str] = None,
        region: Optional[str] = None,
        chassi: Optional[str] = None,
        seller_type: Optional[List[str]] = None,
        drivetrain: Optional[List[str]] = None,
        ownership_type: Optional[List[str]] = None,
        page: int = 1,
    ) -> List[Dict[str, Any]]:
        # If this looks like BlocketAPI.motor_search, prefer building manual filters
        try:
            sig = inspect.signature(self.search_func)
            accepted = set(sig.parameters.keys())
        except Exception:
            accepted = set()

        looks_like_motor = {"page", "make", "price", "modelYear", "milage"} & accepted

        # Prepare mapped values
        mapped_make = map_make(make) if make else None
        # combine models from both args; both may be str or list
        model_list: List[str] = []
        if isinstance(models, list):
            model_list.extend([str(x) for x in models])
        elif models:
            model_list.append(str(models))
        if isinstance(model, list):
            model_list.extend([str(x) for x in model])
        elif model:
            model_list.append(str(model))
        mapped_models = map_models(model_list or None)
        mapped_fuel = map_fuel(fuel)
        mapped_gearbox = map_gearbox(gearbox)
        mapped_chassi = map_chassi(chassi)
        mapped_region = map_region(region)
        mapped_seller = map_seller_type(seller_type)
        mapped_drivetrain = map_drivetrain(drivetrain)
        mapped_ownership = map_ownership_type(ownership_type)

        if looks_like_motor:
            filters: List[Dict[str, Any]] = []
            if mapped_make:
                filters.append({"key": "make", "values": [mapped_make]})
            if mapped_models:
                # Use the exact models provided (including variants like "Cross Country")
                filters.append({"key": "models", "values": mapped_models})
            if mapped_fuel:
                filters.append({"key": "fuel", "values": mapped_fuel})
            if mapped_chassi:
                filters.append({"key": "chassi", "values": [mapped_chassi]})
            if mapped_gearbox:
                filters.append({"key": "gearbox", "values": [mapped_gearbox]})
            if mapped_seller:
                filters.append({"key": "sellerType", "values": mapped_seller})
            if mapped_drivetrain:
                filters.append({"key": "drivetrain", "values": mapped_drivetrain})
            if mapped_ownership:
                filters.append({"key": "ownershipType", "values": mapped_ownership})
            if mapped_region:
                filters.append({"key": "region", "values": [mapped_region]})

            if price_min is not None or price_max is not None:
                start = int(price_min) if price_min is not None else 0
                end = int(price_max) if price_max is not None else 10**9
                filters.append({"key": "price", "range": {"start": str(start), "end": str(end)}})
            if year_min is not None or year_max is not None:
                start = int(year_min) if year_min is not None else 0
                end = int(year_max) if year_max is not None else 9999
                filters.append({"key": "modelYear", "range": {"start": str(start), "end": str(end)}})
            if mileage_min is not None or mileage_max is not None:
                start = int(mileage_min) if mileage_min is not None else 0
                end = int(mileage_max) if mileage_max is not None else 10**9
                filters.append({"key": "milage", "range": {"start": str(start), "end": str(end)}})

            result = self._manual_car_search(page=page, filters=filters)
            return self._extract_listings_from_result(result)

        # Otherwise, build common param set and let the search function handle it
        params: Dict[str, Any] = {
            "make": make,
            "model": model,
            "year_min": year_min,
            "year_max": year_max,
            "price_min": price_min,
            "price_max": price_max,
            "mileage_min": mileage_min,
            "mileage_max": mileage_max,
            "gearbox": gearbox,
            "fuel": fuel,
            "region": region,
            "page": page,
            # Build a generic query if accepted by the target function
            "query": " ".join([x for x in [make, model] if x]),
            # Category hint when applicable
            "category": "bilar",
        }
        # Remove Nones so we don't accidentally pass them
        params = {k: v for k, v in params.items() if v not in (None, "")}
        result = self._call_with_signature(self.search_func, params)
        return self._extract_listings_from_result(result)


# ------------------------------- Row builder ------------------------------- #


def parse_core_fields(raw: Dict[str, Any]) -> Dict[str, Any]:
    flat = flatten(raw)

    # id
    id_val = get_first(flat, ["id", "item_id", "ad_id", "public_id", "dealId"]) or (
        find_first_key_contains(flat, ["id", "ad"]) or (None, None)
    )[1]

    # title
    title = get_first(flat, ["title", "subject", "header", "heading"]) or (
        find_first_key_contains(flat, ["title"]) or (None, None)
    )[1]

    # description/body
    description = get_first(flat, ["description", "body", "text"]) or (
        find_first_key_contains(flat, ["description"]) or (None, None)
    )[1]

    # price
    def _parse_price(val: Any) -> Any:
        if isinstance(val, dict) and "amount" in val:
            val = val.get("amount")
        if isinstance(val, (int, float)):
            return int(val)
        if isinstance(val, str):
            s = val.replace("\u00a0", " ")
            s = re.sub(r"[^0-9]", "", s)
            return int(s) if s.isdigit() else val
        return val

    price = get_first(flat, ["price.value", "pricing.price", "ad_parameters.price"]) or (
        find_first_key_contains(flat, ["price"]) or (None, None)
    )[1]
    price = _parse_price(price)
    currency = get_first(flat, ["price.currency", "currency"]) or "SEK"

    # make / model
    make = get_first(flat, ["make", "vehicle.make", "car.make"]) or (
        find_first_key_contains(flat, ["make"]) or (None, None)
    )[1]
    model = get_first(flat, ["model", "vehicle.model", "car.model"]) or (
        find_first_key_contains(flat, ["model"]) or (None, None)
    )[1]

    # year
    year = get_first(flat, ["year", "year_model", "model_year", "vehicle.year", "car.regDate"]) or (
        find_first_key_contains(flat, ["year"]) or (None, None)
    )[1]

    # mileage
    mileage = get_first(flat, ["mileage", "milage", "odometer", "vehicle.mileage", "car.mileage"]) or (
        find_first_key_contains(flat, ["mileage"]) or (None, None)
    )[1]

    # fuel / gearbox
    fuel = get_first(flat, ["fuel", "fuel_type", "drivmedel", "vehicle.fuel", "car.fuel"]) or (
        find_first_key_contains(flat, ["fuel"]) or (None, None)
    )[1]
    gearbox = get_first(flat, ["gearbox", "transmission", "växellåda", "vehicle.gearbox", "car.gearbox"]) or (
        find_first_key_contains(flat, ["gear", "transmission"]) or (None, None)
    )[1]

    # published date
    published = get_first(flat, ["published_at", "created_at", "time", "posted", "ad_insert_time", "listTime"]) or (
        find_first_key_contains(flat, ["publish"]) or (None, None)
    )[1]
    def _format_ymd(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, (int, float)):
            try:
                import datetime as _dt
                dt = _dt.datetime.utcfromtimestamp(int(v))
                return dt.strftime("%Y-%m-%d")
            except Exception:
                return str(v)
        if isinstance(v, str):
            # ISO 8601 quick parse
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", v)
            if m:
                y, mo, d = m.groups()
                return f"{y}-{mo}-{d}"
            # Convert DD/MM/YYYY to YYYY-MM-DD if encountered
            m2 = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", v)
            if m2:
                d, mo, y = m2.groups()
                return f"{y}-{mo}-{d}"
            # Other date formats not handled; return as-is
            return v
        return str(v)

    # url
    url = get_first(flat, ["url", "public_url", "canonical_url", "share_url", "link"]) or (
        find_first_key_contains(flat, ["url"]) or (None, None)
    )[1]

    # location
    region = get_first(flat, ["location.region", "region", "county", "län", "car.location.region"]) or (
        find_first_key_contains(flat, ["region"]) or (None, None)
    )[1]
    municipality = get_first(flat, ["location.municipality", "municipality", "kommun", "car.location.municipality"]) or (
        find_first_key_contains(flat, ["municipality"]) or (None, None)
    )[1]

    row = {
        "id": id_val or "",
        "title": title or "",
        "published": _format_ymd(published),
        "price": price if price is not None else "",
        "currency": currency or "",
        "make": make or "",
        "model": model or "",
        "year": year if year is not None else "",
        "mileage": mileage if mileage is not None else "",
        "fuel": fuel or "",
        "gearbox": gearbox or "",
        "url": url or "",
        "location.region": region or "",
        "location.municipality": municipality or "",
        # Title helpers
        "title.raw": title or "",
    }

    # If make/model missing, try to parse from title
    if (not row["make"] or not row["model"]) and row["title"]:
        parts = row["title"].split()
        if parts:
            mk = map_make(parts[0])
            if mk:
                row["make"] = row["make"] or mk
            if len(parts) > 1:
                # take second token as model if alnum
                if re.match(r"^[0-9a-zA-Z]+$", parts[1]):
                    row["model"] = row["model"] or parts[1].upper()

    # Refine model for Volvo Cross Country variants based on title/description
    def _refine_model_variant(make_val: str, model_val: str, text: str) -> str:
        mk_n = normalize_text(make_val)
        mdl_n = normalize_text(model_val)
        txt_n = normalize_text(text)
        if not model_val:
            return model_val
        if mk_n == "volvo" and "cross country" in txt_n and "cross country" not in mdl_n:
            return f"{model_val} Cross Country"
        return model_val

    row["model"] = _refine_model_variant(row.get("make", ""), row.get("model", ""), (title or "") + " " + (description or ""))

    # Title / search helpers
    title_norm = normalize_text(row["title.raw"]) if row["title.raw"] else ""
    desc_norm = normalize_text(str(description or ""))
    tokens = tokenize((title or "") + " " + (description or ""))
    row["title.norm"] = title_norm
    row["title.tokens"] = " ".join(tokens)
    row["title.bigrams"] = " | ".join(make_ngrams(tokens, 2))
    row["title.trigrams"] = " | ".join(make_ngrams(tokens, 3))
    # Search blob: title + description + key specs
    blob = " ".join(
        [
            title_norm,
            desc_norm,
            normalize_text(str(make or "")),
            normalize_text(str(model or "")),
            normalize_text(str(year or "")),
            normalize_text(str(fuel or "")),
            normalize_text(str(gearbox or "")),
        ]
    )
    row["search_blob"] = re.sub(r"\s+", " ", blob).strip()

    # Trim detection
    row["trim.detected"] = detect_trim(row.get("make"), (title or "") + " " + (description or "")) or ""

    # Feature detection (use title + description + equipment labels)
    equip_labels = extract_equipment_labels(raw)
    combined_text = ((title or "") + " " + (description or "") + " " + " ".join(equip_labels)).strip()
    feats, one_hot = detect_features(combined_text)
    row["features.detected"] = " | ".join(feats)
    row.update(one_hot)

    # Color detection (structured preferred, fallback to text)
    row["color"] = extract_color(flat, combined_text)

    # Drivetrain (text-based inference). Display as AWD or 2WD.
    # Default to 2WD unless AWD is explicitly detected.
    driv = "2WD"
    t = normalize_text(combined_text)
    if row.get("feat.awd_4wd") == 1 or any(x in t for x in ["4wd", "awd", "4x4", "fyrhjulsdrift", "fyrhjulsdriven"]):
        driv = "AWD"
    row["drivning"] = driv

    # Horsepower detection (hk / hp)
    hp_val = ""
    m = re.search(r"\b(\d{2,4})\s*(hk|hp)\b", combined_text, flags=re.IGNORECASE)
    if m:
        try:
            hp_i = int(m.group(1))
            if 50 <= hp_i <= 1500:
                hp_val = hp_i
        except Exception:
            pass
    row["hp"] = hp_val

    # Seller info
    row.update(extract_seller_info(flat, (title or "") + " " + (description or "")))

    # Add all raw flattened fields under 'raw.' prefix
    for k, v in flat.items():
        rk = f"raw.{k}"
        if rk not in row:
            row[rk] = v

    return row


def compute_column_order(keys: List[str]) -> List[str]:
    # Priority groups: core → trim/features → seller → helpers → raw → rest
    core = [
        "id",
        "title",
        "published",
        "price",
        "currency",
        "make",
        "model",
        "year",
        "mileage",
        "fuel",
        "gearbox",
        "url",
        "location.region",
        "location.municipality",
    ]
    feature_keys = [k for k in keys if k.startswith("feat.")]
    feature_keys.sort()
    seller_keys = [k for k in keys if k.startswith("seller.")]
    seller_keys.sort()
    helper = [
        "trim.detected",
        "features.detected",
        "title.raw",
        "title.norm",
        "title.tokens",
        "title.bigrams",
        "title.trigrams",
        "search_blob",
    ]
    raw_keys = [k for k in keys if k.startswith("raw.")]
    raw_keys.sort()

    ordered: List[str] = []
    for group in [core, ["trim.detected", "features.detected"], feature_keys, seller_keys, helper, raw_keys]:
        for k in group:
            if k in keys and k not in ordered:
                ordered.append(k)

    # Append any remaining keys in sorted order
    for k in sorted(keys):
        if k not in ordered:
            ordered.append(k)
    return ordered


def write_csv(rows: List[Dict[str, Any]], path: str) -> None:
    if not rows:
        eprint("No rows to write; CSV will be empty.")
        ensure_dir_for_file(path)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            f.write("")
        return
    ensure_dir_for_file(path)

    # Build Swedish header and map values; features last
    # Use union of all feat.* keys seen across rows
    feat_canonicals = []  # list of (canonical_key, sv_label)
    seen_canon = set()
    for r in rows:
        for k in r.keys():
            if not k.startswith("feat."):
                continue
            canon = k[5:]
            if canon in seen_canon:
                continue
            seen_canon.add(canon)
            label = FEATURE_LABEL_SV.get(canon)
            if not label:
                # Fallback: Title Case, underscores -> spaces
                label = canon.replace("_", " ").strip().title()
            feat_canonicals.append((canon, label))
    # Sort by Swedish label
    feat_canonicals.sort(key=lambda x: x[1].lower())

    header_sv = [
        "märke",
        "modell",
        "år",
        "pris",
        "valuta",
        "miltal",
        "bränsle",
        "växellåda",
        "drivning",
        "färg",
        "hästkrafter",
        "trim.detected",
        "region",
        "kommun",
        "titel",
        "publicerad",
        "url",
        "säljare.typ",
        "säljare.namn",
        "features.detected",
    ] + [label for _, label in feat_canonicals]

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=header_sv, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            seller_type_val = r.get("seller.type", "")
            if isinstance(seller_type_val, str):
                st_norm = seller_type_val.lower()
                if st_norm in ("company", "dealer", "företag", "foretag"):
                    seller_type_val = "Företag"
                elif st_norm in ("private", "privat"):
                    seller_type_val = "Privat"
            out = {
                "märke": r.get("make", ""),
                "modell": r.get("model", ""),
                "år": r.get("year", ""),
                "pris": r.get("price", ""),
                "valuta": r.get("currency", ""),
                "miltal": r.get("mileage", ""),
                "bränsle": r.get("fuel", ""),
                "växellåda": r.get("gearbox", ""),
                "drivning": r.get("drivning", ""),
                "färg": r.get("color", ""),
                "hästkrafter": r.get("hp", ""),
                "trim.detected": r.get("trim.detected", ""),
                "region": r.get("location.region", ""),
                "kommun": r.get("location.municipality", ""),
                "titel": r.get("title", ""),
                "publicerad": r.get("published", ""),
                "url": r.get("url", ""),
                "säljare.typ": seller_type_val,
                "säljare.namn": r.get("seller.name", ""),
                "features.detected": r.get("features.detected", ""),
            }
            for canon, label in feat_canonicals:
                out[label] = r.get(f"feat.{canon}", 0)
            w.writerow(out)


def write_jsonl(objs: Iterable[Dict[str, Any]], path: str) -> None:
    ensure_dir_for_file(path)
    with open(path, "w", encoding="utf-8") as f:
        for o in objs:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")


def fetch_all_listings(
    *,
    pages: int,
    make: Optional[str] = None,
    model: Optional[List[str]] = None,
    models: Optional[List[str]] = None,
    year_min: Optional[int] = None,
    year_max: Optional[int] = None,
    price_min: Optional[int] = None,
    price_max: Optional[int] = None,
    mileage_min: Optional[int] = None,
    mileage_max: Optional[int] = None,
    gearbox: Optional[str] = None,
    fuel: Optional[str] = None,
    region: Optional[str] = None,
    chassi: Optional[str] = None,
    seller_type: Optional[List[str]] = None,
    drivetrain: Optional[List[str]] = None,
    ownership_type: Optional[List[str]] = None,
    debug: bool = False,
    fetch_all: bool = False,
    pattern: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    adapter = BlocketAdapter(debug=debug)
    all_raw: List[Dict[str, Any]] = []
    p = 1
    target_pages: Optional[int] = None if fetch_all else pages
    # Prepare quick client-side targets for early-exit
    model_targets = [normalize_text(m) for m in (model or []) if m]
    region_norm = normalize_text(region) if region else ""
    title_patterns = [normalize_text(p) for p in (pattern or []) if p]

    def _page_keeper_count(items: List[Dict[str, Any]]) -> int:
        if not items:
            return 0
        keep = 0
        for it in items:
            if model_targets:
                # Check likely fields for model text
                title = str(it.get("heading") or it.get("title") or it.get("subject") or "")
                mdl = str(
                    (it.get("car") or {}).get("model")
                    if isinstance(it.get("car"), dict)
                    else it.get("model", "")
                )
                hay = normalize_text(title + " " + mdl)
                if not any(t and t in hay for t in model_targets):
                    continue
            if region_norm:
                reg = ""
                car = it.get("car") if isinstance(it, dict) else None
                if isinstance(car, dict):
                    reg = str(((car.get("location") or {}).get("region")) or "")
                reg2 = str(it.get("region", ""))
                if region_norm not in normalize_text(reg + " " + reg2):
                    continue
            if title_patterns:
                head = str(it.get("heading") or it.get("title") or it.get("subject") or "")
                hnorm = normalize_text(head)
                if not any(tp in hnorm for tp in title_patterns):
                    continue
            keep += 1
        return keep
    while True:
        if target_pages:
            eprint(f"Fetching page {p}/{target_pages}...")
        else:
            eprint(f"Fetching page {p}...")
        try:
            results = adapter.motor_search(
                make=make,
                model=model,
                models=models,
                year_min=year_min,
                year_max=year_max,
                price_min=price_min,
                price_max=price_max,
                mileage_min=mileage_min,
                mileage_max=mileage_max,
                gearbox=gearbox,
                fuel=fuel,
                region=region,
                chassi=chassi,
                seller_type=seller_type,
                drivetrain=drivetrain,
                ownership_type=ownership_type,
                page=p,
            )
        except Exception as e:
            if debug:
                import traceback
                traceback.print_exc()
            raise RuntimeError(
                f"Blocket API call failed on page {p}: {e}. Consider setting BLOCKET_API_FUNC or enable --debug to inspect parameter mapping."
            ) from e
        if not results:
            eprint(f"No results on page {p}; stopping.")
            break
        # Early-exit: if server-side filters are broad and client-side
        # model/region leave nothing on the first page, stop to avoid
        # fetching hundreds of irrelevant pages when --all is used.
        if fetch_all and p == 1:
            keepers = _page_keeper_count(results if isinstance(results, list) else [])
            if keepers == 0 and (model_targets or region_norm):
                eprint("No client-side matches on first page; stopping.")
                break
        # Ensure each item is a dict
        for item in results:
            if isinstance(item, dict):
                all_raw.append(item)
            else:
                all_raw.append({"_raw": item})
        # Determine total pages if fetching all
        if fetch_all and target_pages is None:
            tp = adapter.last_total_pages()
            if isinstance(tp, int) and tp > 0:
                target_pages = tp
                if debug:
                    eprint(f"[blocket] total pages reported: {target_pages}")
        # Stop if reached target
        if target_pages is not None and p >= target_pages:
            break
        p += 1
        time.sleep(0.1)

    # Build rows
    rows: List[Dict[str, Any]] = []
    for raw in all_raw:
        rows.append(parse_core_fields(raw))

    # If the chosen API doesn't accept 'model' but the user provided one,
    # filter client-side by model token presence in title/description/raw model.
    if model and not adapter.accepts("model"):
        targets = [normalize_text(m) for m in (model or []) if m]
        filtered_rows: List[Dict[str, Any]] = []
        filtered_raw: List[Dict[str, Any]] = []
        for r, raw in zip(rows, all_raw):
            title_norm = r.get("title.norm", "")
            raw_model = normalize_text(str(r.get("raw.vehicle.model", r.get("raw.car.model", r.get("model", "")))))
            hay = " ".join([title_norm, raw_model])
            if any(t and t in hay for t in targets):
                filtered_rows.append(r)
                filtered_raw.append(raw)
        if debug:
            eprint(f"[blocket] Client-side filtered by models {targets}: {len(filtered_rows)}/{len(rows)} remain")
        rows, all_raw = filtered_rows, filtered_raw

    # Client-side region filter for robustness
    if region:
        rnorm = normalize_text(region)
        filtered_rows: List[Dict[str, Any]] = []
        filtered_raw: List[Dict[str, Any]] = []
        for r, raw in zip(rows, all_raw):
            r1 = normalize_text(str(r.get("location.region", "")))
            r2 = normalize_text(str(r.get("raw.car.location.region", r.get("raw.location.region", ""))))
            if rnorm and (rnorm in r1 or rnorm in r2):
                filtered_rows.append(r)
                filtered_raw.append(raw)
        if debug:
            eprint(f"[blocket] Client-side filtered by region '{region}': {len(filtered_rows)}/{len(rows)} remain")
        rows, all_raw = filtered_rows, filtered_raw

    # Client-side title pattern filter (case-insensitive substring on title only)
    if title_patterns:
        filtered_rows: List[Dict[str, Any]] = []
        filtered_raw: List[Dict[str, Any]] = []
        for r, raw in zip(rows, all_raw):
            t = normalize_text(str(r.get("title", "")))
            if any(tp in t for tp in title_patterns):
                filtered_rows.append(r)
                filtered_raw.append(raw)
        if debug:
            eprint(f"[blocket] Client-side filtered by title patterns {title_patterns}: {len(filtered_rows)}/{len(rows)} remain")
        rows, all_raw = filtered_rows, filtered_raw
    
    # Enrich missing color/drivning/hp from ad details when possible
    def _guess_ad_id(r: Dict[str, Any], raw: Dict[str, Any]) -> Optional[str]:
        for key in ("raw.data.ad_id", "raw.ad_id", "raw.adId", "raw.adid", "raw.dealId", "id", "dealId"):
            v = r.get(key)
            if not v and key.startswith("raw."):
                v = raw
                for part in key.split(".")[1:]:
                    v = v.get(part) if isinstance(v, dict) else None
            if v:
                s = str(v)
                if s.isdigit():
                    return s
        url = r.get("url") or r.get("raw.link") or r.get("link")
        if url:
            m = re.search(r"(\d{6,})", str(url))
            if m:
                return m.group(1)
        return None

    for r, raw in zip(rows, all_raw):
        need = not r.get("color") or not r.get("drivning") or not r.get("hp")
        if not need:
            continue
        ad_id = _guess_ad_id(r, raw)
        if not ad_id:
            continue
        try:
            detail = adapter.get_ad_by_id_json(ad_id)
            data = detail.get("data", {}) if isinstance(detail, dict) else {}
            pgs = data.get("parameter_groups") or []
            def _param_lookup(*labels: str) -> Optional[str]:
                lab_norms = [normalize_text(x) for x in labels]
                for g in pgs:
                    params = g.get("parameters") if isinstance(g, dict) else None
                    if not isinstance(params, list):
                        continue
                    for p in params:
                        if not isinstance(p, dict):
                            continue
                        lab = normalize_text(str(p.get("label", "")))
                        val = str(p.get("value", "")).strip()
                        if lab in lab_norms and val:
                            return val
                return None

        
            if not r.get("color"):
                col = _param_lookup("Färg", "Farge", "Farb", "Color", "Kulör")
                if col:
                    r["color"] = extract_color(flatten({"color": col}), col)

            if not r.get("drivning"):
                drv = _param_lookup("Hjuldrift", "Drivning", "Drivhjul", "Drivlina", "Drivning (hjuldrift)")
                if drv:
                    t = normalize_text(drv)
                    if any(x in t for x in ["4wd", "awd", "4x4", "fyrhjuls"]):
                        r["drivning"] = "4WD"
                    elif any(x in t for x in ["2wd", "tvahjuls", "framhjuls", "bakhjuls", "fwd", "rwd"]):
                        r["drivning"] = "2WD"

            if not r.get("hp"):
                hp = _param_lookup("Hästkrafter", "Effekt", "Motorstyrka")
                if hp:
                    m = re.search(r"(\d{2,4})", hp)
                    if m:
                        try:
                            hp_i = int(m.group(1))
                            if 50 <= hp_i <= 1500:
                                r["hp"] = hp_i
                        except Exception:
                            pass
        except Exception as e:
            if debug:
                eprint(f"[blocket] enrich failed for ad {ad_id}: {e}")
            continue
    return rows, all_raw


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Scrape Blocket cars to CSV/JSONL using blocket_api.")
    ap.add_argument("--make", type=str, default=None)
    ap.add_argument("--model", action="append", default=None, help="Optional, repeatable: model(s) to include. Accepts comma or space separated too.")
    ap.add_argument("--models", action="append", default=None, help="Optional, repeatable: specific models to include (e.g., --models V40 --models XC60)")
    ap.add_argument("--year-min", type=int, default=None)
    ap.add_argument("--year-max", type=int, default=None)
    ap.add_argument("--price-min", type=int, default=None)
    ap.add_argument("--price-max", type=int, default=None)
    ap.add_argument("--mileage-min", type=int, default=None)
    ap.add_argument("--mileage-max", type=int, default=None)
    ap.add_argument("--gearbox", type=str, default=None)
    ap.add_argument("--fuel", type=str, default=None)
    ap.add_argument("--region", type=str, default=None)
    ap.add_argument("--chassi", type=str, default=None, help="Body type (Kombi, SUV, Sedan, Halvkombi, Coupé, Cab, Familjebuss, Yrkesfordon)")
    ap.add_argument("--seller-type", action="append", default=None, help="Repeatable: Företag/Privat (or english synonyms)")
    ap.add_argument("--drivetrain", action="append", default=None, help="Repeatable: Tvåhjulsdriven/Fyrhjulsdriven/Framhjulsdriven/Bakhjulsdriven (or 2WD/4WD/AWD/FWD/RWD)")
    ap.add_argument("--ownership-type", action="append", default=None, help="Repeatable: Köpa/Leasing/Privatleasing")
    ap.add_argument("--pattern", action="append", default=None, help="Repeatable: case-insensitive substring to match in title (e.g., --pattern Summum)")
    ap.add_argument("--pages", type=int, default=1, help="Max pages to fetch (ignored if --all)")
    ap.add_argument("--outfile", type=str, default="output/cars.csv")
    ap.add_argument("--jsonl", type=str, default=None, help="Optional raw JSONL output path")
    ap.add_argument("--debug", action="store_true", help="Enable debug logging for adapter and mapping")
    ap.add_argument("--all", action="store_true", help="Fetch all pages of results")
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        rows, raw = fetch_all_listings(
            pages=args.pages,
            make=args.make,
            model=args.model,
            models=args.models,
            year_min=args.year_min,
            year_max=args.year_max,
            price_min=args.price_min,
            price_max=args.price_max,
            mileage_min=args.mileage_min,
            mileage_max=args.mileage_max,
            gearbox=args.gearbox,
            fuel=args.fuel,
            region=args.region,
            chassi=args.chassi,
            seller_type=args.seller_type,
            drivetrain=args.drivetrain,
            ownership_type=args.ownership_type,
            debug=args.debug,
            fetch_all=args.all,
            pattern=args.pattern,
        )
    except Exception as e:
        eprint(str(e))
        return 2

    if args.jsonl:
        write_jsonl(raw, args.jsonl)
        eprint(f"Wrote raw JSONL: {args.jsonl}")
    write_csv(rows, args.outfile)
    eprint(f"Wrote CSV: {args.outfile} ({len(rows)} rows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

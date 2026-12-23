#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Proxy Atlas — public proxy list aggregator. Core: stdlib; tray: Pillow/pystray."""
from __future__ import annotations

import csv
import ipaddress
import json
import os
import subprocess
import sys
from pathlib import Path
import queue
import re
import socket
import ssl
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import local_updater
from tray_support import TrayController

APP_NAME = "Proxy Atlas"
INSTALL_DIR = Path(__file__).resolve().parent
APP_VERSION = local_updater.installed_version(INSTALL_DIR)
TRAY_IMAGE = INSTALL_DIR / "assets" / "proxy_atlas_tray.png"
ICON_PATH = INSTALL_DIR / "assets" / "proxy_atlas.ico"
ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ProxyAtlas"
CACHE_PATH = ROOT / "cache.json"
FAVORITES_PATH = ROOT / "favorites.json"
SOURCES_PATH = ROOT / "sources.txt"
SOURCE_MIGRATION_MARKER = "# Bundled feeds v1.5.7 (additions are applied once; you may remove them)"
SETTINGS_PATH = ROOT / "settings.json"
HISTORY_PATH = ROOT / "history.json"
TEST_HOST = "example.com"  # Test only the public IANA example site.
MAX_RESPONSE_BYTES = 24 * 1024 * 1024
MAX_TESTS = 5000
FETCH_TIMEOUT = 18
TEST_TIMEOUT = 8
CHECK_MAX_AGE_SECONDS = 15 * 60
DEFAULT_GOOD_MS = 2500
EXCELLENT_MS = 800
MAX_REPLY_BYTES = 48 * 1024
# A gap of more than 36 hours means that continuous operation was not observed.
MAX_STREAK_GAP = timedelta(hours=36)
MAX_HISTORY_ROWS = 100000
STABILITY_OPTIONS = {"Any duration": 0, "At least 1 day": 1, "At least 7 days": 7,
                     "At least 14 days": 14, "At least 30 days": 30}

# Separate source-pool size from the number of expensive end-to-end checks.
DEFAULT_SETTINGS = {
    "language": "en",
    "max_proxies": 10000,  # 0 means unlimited, favorite entries are never deleted.
    "checks_per_batch": 500,
    "refresh_minutes": 15,
    "source_timeout": 18,
    "test_timeout": 8,
    "parallel_checks": 12,
    "good_ms": 2500,
    "freshness_minutes": 15,
    "auto_refresh": True,
    "auto_check": True,
    "auto_check_all": True,
    "check_selected_country": True,
    "filter_good": False,  # Show newly discovered/unverified proxies immediately.
    "filter_excellent": False,
    "hide_outdated_except_favorites": False,
    "display_defaults_v159": True,
    "close_to_tray": True,
    "minimize_to_tray": True,
}
SETTING_RANGES = {
    "max_proxies": (0, 100000), "checks_per_batch": (1, MAX_TESTS),
    "refresh_minutes": (5, 1440), "source_timeout": (5, 60),
    "test_timeout": (2, 45), "parallel_checks": (1, 32),
    "good_ms": (800, 15000), "freshness_minutes": (5, 240),
}


def validate_settings(data):
    """Validate user settings (without trusting arbitrary JSON object contents)."""
    if not isinstance(data, dict):
        raise ValueError("Settings must be a JSON object")
    result = DEFAULT_SETTINGS.copy()
    for key, default in DEFAULT_SETTINGS.items():
        if key not in data:
            continue
        val = data[key]
        if key == "language":
            if type(val) is not str or val not in ("en", "ru"):
                raise ValueError("language: choose en or ru")
        elif isinstance(default, bool):
            if type(val) is not bool:
                raise ValueError(f"{key}: expected true or false")
        else:
            low, high = SETTING_RANGES[key]
            if type(val) is not int or not low <= val <= high:
                raise ValueError(f"{key}: number from {low} to {high}")
        result[key] = val
    return result


def load_settings_file(path=SETTINGS_PATH):
    if not path.exists():
        return DEFAULT_SETTINGS.copy()
    raw = json.loads(path.read_text(encoding="utf-8"))
    # Existing installations defaulted to "good only" and concealed all new
    # addresses. Migrate that old default once, without discarding other settings.
    if isinstance(raw, dict) and "display_defaults_v159" not in raw:
        raw = dict(raw)
        raw["filter_good"] = False
        raw["display_defaults_v159"] = True
    return validate_settings(raw)


def save_settings_file(data, path=SETTINGS_PATH):
    """Atomic write; never overwrites proxy cache or favorites."""
    validated = validate_settings(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def utc_now():
    return datetime.now(timezone.utc)


def validated_streak(data, now=None):
    """Only accept a locally recorded, recent chain of successful checks."""
    if not isinstance(data, dict):
        return None
    try:
        start = datetime.fromisoformat(data.get("streak_started", ""))
        last = datetime.fromisoformat(data.get("streak_last", ""))
        checks = data.get("streak_checks", 0)
        current = now or utc_now()
        if (start.tzinfo is None or last.tzinfo is None or type(checks) is not int
                or not 1 <= checks <= 1_000_000 or not start <= last <= current
                or current - last > MAX_STREAK_GAP):
            return None
        return {"streak_started": start.isoformat(), "streak_last": last.isoformat(),
                "streak_checks": checks}
    except (ValueError, TypeError, OverflowError):
        return None


def record_check_history(row, successful, now=None):
    """Failed tests and gaps reset a streak, not the independent favorite flag."""
    current = now or utc_now()
    previous = validated_streak(row, now=current) if successful else None
    if previous:
        row.update(previous)
        row["streak_last"] = current.isoformat()
        row["streak_checks"] += 1
    elif successful:
        row.update(streak_started=current.isoformat(), streak_last=current.isoformat(),
                   streak_checks=1)
    else:
        row.update(streak_started="", streak_last="", streak_checks=0)


def observed_days(row, now=None):
    """Full elapsed 24-hour periods with no failed checks and no >36h gaps."""
    streak = validated_streak(row, now=now)
    if not streak or streak["streak_checks"] < 2:
        return 0
    start = datetime.fromisoformat(streak["streak_started"])
    last = datetime.fromisoformat(streak["streak_last"])
    return max(0, int((last - start).total_seconds() // 86400))


def stability_display(row, language="en", now=None):
    """Describe observation history without presenting zero days as an unknown error."""
    streak = validated_streak(row, now)
    if not streak:
        return "Нет истории" if language == "ru" else "No history"
    if streak["streak_checks"] < 2:
        return "Первая проверка" if language == "ru" else "First check"
    days = observed_days(row, now)
    if days == 0:
        return "Меньше суток" if language == "ru" else "Under 1 day"
    return f"{days} дн." if language == "ru" else f"{days} days"


def history_check_due(row, now=None):
    """Revisit a previously successful proxy before its 36h history gap expires."""
    current = now or utc_now()
    streak = validated_streak(row, current)
    return bool(streak and current - datetime.fromisoformat(streak["streak_last"])
                >= timedelta(hours=18))


def load_history_file(path=HISTORY_PATH, now=None):
    """Keep observations even if a proxy disappears from one source update."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid proxy history format")
    current = now or utc_now()
    result = {}
    for key, value in list(data.items())[:MAX_HISTORY_ROWS]:
        if not isinstance(key, str) or len(key) > 110:
            continue
        streak = validated_streak(value, current)
        if streak:
            result[key] = streak
    return result


def save_history_file(history, path=HISTORY_PATH, now=None):
    current = now or utc_now()
    active = [(key, validated_streak(value, current)) for key, value in history.items()]
    active = [(key, entry) for key, entry in active if entry is not None]
    active.sort(key=lambda item: item[1]["streak_last"], reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(dict(active[:MAX_HISTORY_ROWS]), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def trim_proxy_pool(merged, previous, limit, preferred_country=None):
    """Keep favorite rows, then select at most `limit` total rows when possible."""
    if not limit or len(merged) <= limit:
        return merged
    favorites = [r for r in merged.values() if previous.get(r["key"], {}).get("favorite")]
    remaining = max(0, limit - len(favorites))
    candidates = [r for r in merged.values() if not previous.get(r["key"], {}).get("favorite")]
    candidates.sort(key=lambda r: (
        -int(bool(preferred_country) and r["country"] == preferred_country),
        -observed_days(r),
        -int(previous.get(r["key"], {}).get("confirmed", 0) == 2),
        -len(r["sources"]), -bool(r["country"]), r["key"],
    ))
    selected = favorites + candidates[:remaining]
    return {r["key"]: r for r in selected}


# Openly published, machine-readable files. Users may add HTTPS TXT sources in sources.txt.
SOURCES = [
    ("ProxyScrape", "https://raw.githubusercontent.com/ProxyScrape/free-proxy-list/main/proxies/all/data.json", "json", "auto"),
    ("Proxifly", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.json", "json", "auto"),
    ("TheSpeedX HTTP", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "txt", "http"),
    ("TheSpeedX SOCKS4", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt", "txt", "socks4"),
    ("TheSpeedX SOCKS5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "txt", "socks5"),
    ("Monosans HTTP", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "txt", "http"),
    ("Monosans SOCKS4", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks4.txt", "txt", "socks4"),
    ("Monosans SOCKS5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "txt", "socks5"),
    ("Monosans metadata", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json", "json", "auto"),
    ("HProxy metadata", "https://hproxy.com/api/proxy-list?format=json", "json", "auto"),
    ("Databay HTTP", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/http.txt", "txt", "http"),
    ("Databay SOCKS4", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/socks4.txt", "txt", "socks4"),
    ("Databay SOCKS5", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/socks5.txt", "txt", "socks5"),
]
LEGACY_SOURCE_COUNT = 8
MAX_SOURCES = 60
COUNTRIES = {
    "AE": "UAE", "AR": "Argentina", "AT": "Austria", "AU": "Australia",
    "BE": "Belgium", "BG": "Bulgaria", "BR": "Brazil", "BY": "Belarus",
    "CA": "Canada", "CH": "Switzerland", "CN": "China", "CZ": "Czechia",
    "DE": "Germany", "DK": "Denmark", "EE": "Estonia", "ES": "Spain",
    "FI": "Finland", "FR": "France", "GB": "United Kingdom", "GR": "Greece",
    "HK": "Hong Kong", "HU": "Hungary", "ID": "Indonesia", "IE": "Ireland",
    "IL": "Israel", "IN": "India", "IT": "Italy", "JP": "Japan",
    "KR": "South Korea", "KZ": "Kazakhstan", "LT": "Lithuania", "LV": "Latvia",
    "MD": "Moldova", "MX": "Mexico", "MY": "Malaysia", "NL": "Netherlands",
    "NO": "Norway", "NZ": "New Zealand", "PH": "Philippines", "PL": "Poland",
    "PT": "Portugal", "RO": "Romania", "RS": "Serbia", "RU": "Russia",
    "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore", "SK": "Slovakia",
    "TH": "Thailand", "TR": "Turkey", "TW": "Taiwan", "UA": "Ukraine",
    "US": "United States", "VN": "Vietnam", "ZA": "South Africa", "ZZ": "Unknown",
}

# Built-in ISO name catalog; no runtime dependency on Babel, geolocation APIs or pycountry.
COUNTRIES.update({'AD': 'Andorra',
 'AE': 'United Arab Emirates',
 'AF': 'Afghanistan',
 'AG': 'Antigua & Barbuda',
 'AI': 'Anguilla',
 'AL': 'Albania',
 'AM': 'Armenia',
 'AO': 'Angola',
 'AQ': 'Antarctica',
 'AR': 'Argentina',
 'AS': 'American Samoa',
 'AT': 'Austria',
 'AU': 'Australia',
 'AW': 'Aruba',
 'AX': 'Åland Islands',
 'AZ': 'Azerbaijan',
 'BA': 'Bosnia & Herzegovina',
 'BB': 'Barbados',
 'BD': 'Bangladesh',
 'BE': 'Belgium',
 'BF': 'Burkina Faso',
 'BG': 'Bulgaria',
 'BH': 'Bahrain',
 'BI': 'Burundi',
 'BJ': 'Benin',
 'BL': 'St. Barthélemy',
 'BM': 'Bermuda',
 'BN': 'Brunei',
 'BO': 'Bolivia',
 'BQ': 'Caribbean Netherlands',
 'BR': 'Brazil',
 'BS': 'Bahamas',
 'BT': 'Bhutan',
 'BV': 'Bouvet Island',
 'BW': 'Botswana',
 'BY': 'Belarus',
 'BZ': 'Belize',
 'CA': 'Canada',
 'CC': 'Cocos (Keeling) Islands',
 'CD': 'Congo - Kinshasa',
 'CF': 'Central African Republic',
 'CG': 'Congo - Brazzaville',
 'CH': 'Switzerland',
 'CI': 'Côte d’Ivoire',
 'CK': 'Cook Islands',
 'CL': 'Chile',
 'CM': 'Cameroon',
 'CN': 'China',
 'CO': 'Colombia',
 'CR': 'Costa Rica',
 'CU': 'Cuba',
 'CV': 'Cape Verde',
 'CW': 'Curaçao',
 'CX': 'Christmas Island',
 'CY': 'Cyprus',
 'CZ': 'Czechia',
 'DE': 'Germany',
 'DJ': 'Djibouti',
 'DK': 'Denmark',
 'DM': 'Dominica',
 'DO': 'Dominican Republic',
 'DZ': 'Algeria',
 'EC': 'Ecuador',
 'EE': 'Estonia',
 'EG': 'Egypt',
 'EH': 'Western Sahara',
 'ER': 'Eritrea',
 'ES': 'Spain',
 'ET': 'Ethiopia',
 'FI': 'Finland',
 'FJ': 'Fiji',
 'FK': 'Falkland Islands',
 'FM': 'Micronesia',
 'FO': 'Faroe Islands',
 'FR': 'France',
 'GA': 'Gabon',
 'GB': 'United Kingdom',
 'GD': 'Grenada',
 'GE': 'Georgia',
 'GF': 'French Guiana',
 'GG': 'Guernsey',
 'GH': 'Ghana',
 'GI': 'Gibraltar',
 'GL': 'Greenland',
 'GM': 'Gambia',
 'GN': 'Guinea',
 'GP': 'Guadeloupe',
 'GQ': 'Equatorial Guinea',
 'GR': 'Greece',
 'GS': 'South Georgia & South Sandwich Islands',
 'GT': 'Guatemala',
 'GU': 'Guam',
 'GW': 'Guinea-Bissau',
 'GY': 'Guyana',
 'HK': 'Hong Kong SAR China',
 'HM': 'Heard & McDonald Islands',
 'HN': 'Honduras',
 'HR': 'Croatia',
 'HT': 'Haiti',
 'HU': 'Hungary',
 'ID': 'Indonesia',
 'IE': 'Ireland',
 'IL': 'Israel',
 'IM': 'Isle of Man',
 'IN': 'India',
 'IO': 'British Indian Ocean Territory',
 'IQ': 'Iraq',
 'IR': 'Iran',
 'IS': 'Iceland',
 'IT': 'Italy',
 'JE': 'Jersey',
 'JM': 'Jamaica',
 'JO': 'Jordan',
 'JP': 'Japan',
 'KE': 'Kenya',
 'KG': 'Kyrgyzstan',
 'KH': 'Cambodia',
 'KI': 'Kiribati',
 'KM': 'Comoros',
 'KN': 'St. Kitts & Nevis',
 'KP': 'North Korea',
 'KR': 'South Korea',
 'KW': 'Kuwait',
 'KY': 'Cayman Islands',
 'KZ': 'Kazakhstan',
 'LA': 'Laos',
 'LB': 'Lebanon',
 'LC': 'St. Lucia',
 'LI': 'Liechtenstein',
 'LK': 'Sri Lanka',
 'LR': 'Liberia',
 'LS': 'Lesotho',
 'LT': 'Lithuania',
 'LU': 'Luxembourg',
 'LV': 'Latvia',
 'LY': 'Libya',
 'MA': 'Morocco',
 'MC': 'Monaco',
 'MD': 'Moldova',
 'ME': 'Montenegro',
 'MF': 'St. Martin',
 'MG': 'Madagascar',
 'MH': 'Marshall Islands',
 'MK': 'North Macedonia',
 'ML': 'Mali',
 'MM': 'Myanmar (Burma)',
 'MN': 'Mongolia',
 'MO': 'Macao SAR China',
 'MP': 'Northern Mariana Islands',
 'MQ': 'Martinique',
 'MR': 'Mauritania',
 'MS': 'Montserrat',
 'MT': 'Malta',
 'MU': 'Mauritius',
 'MV': 'Maldives',
 'MW': 'Malawi',
 'MX': 'Mexico',
 'MY': 'Malaysia',
 'MZ': 'Mozambique',
 'NA': 'Namibia',
 'NC': 'New Caledonia',
 'NE': 'Niger',
 'NF': 'Norfolk Island',
 'NG': 'Nigeria',
 'NI': 'Nicaragua',
 'NL': 'Netherlands',
 'NO': 'Norway',
 'NP': 'Nepal',
 'NR': 'Nauru',
 'NU': 'Niue',
 'NZ': 'New Zealand',
 'OM': 'Oman',
 'PA': 'Panama',
 'PE': 'Peru',
 'PF': 'French Polynesia',
 'PG': 'Papua New Guinea',
 'PH': 'Philippines',
 'PK': 'Pakistan',
 'PL': 'Poland',
 'PM': 'St. Pierre & Miquelon',
 'PN': 'Pitcairn Islands',
 'PR': 'Puerto Rico',
 'PS': 'Palestinian Territories',
 'PT': 'Portugal',
 'PW': 'Palau',
 'PY': 'Paraguay',
 'QA': 'Qatar',
 'RE': 'Réunion',
 'RO': 'Romania',
 'RS': 'Serbia',
 'RU': 'Russia',
 'RW': 'Rwanda',
 'SA': 'Saudi Arabia',
 'SB': 'Solomon Islands',
 'SC': 'Seychelles',
 'SD': 'Sudan',
 'SE': 'Sweden',
 'SG': 'Singapore',
 'SH': 'St. Helena',
 'SI': 'Slovenia',
 'SJ': 'Svalbard & Jan Mayen',
 'SK': 'Slovakia',
 'SL': 'Sierra Leone',
 'SM': 'San Marino',
 'SN': 'Senegal',
 'SO': 'Somalia',
 'SR': 'Suriname',
 'SS': 'South Sudan',
 'ST': 'São Tomé & Príncipe',
 'SV': 'El Salvador',
 'SX': 'Sint Maarten',
 'SY': 'Syria',
 'SZ': 'Eswatini',
 'TC': 'Turks & Caicos Islands',
 'TD': 'Chad',
 'TF': 'French Southern Territories',
 'TG': 'Togo',
 'TH': 'Thailand',
 'TJ': 'Tajikistan',
 'TK': 'Tokelau',
 'TL': 'Timor-Leste',
 'TM': 'Turkmenistan',
 'TN': 'Tunisia',
 'TO': 'Tonga',
 'TR': 'Türkiye',
 'TT': 'Trinidad & Tobago',
 'TV': 'Tuvalu',
 'TW': 'Taiwan',
 'TZ': 'Tanzania',
 'UA': 'Ukraine',
 'UG': 'Uganda',
 'UM': 'U.S. Outlying Islands',
 'US': 'United States',
 'UY': 'Uruguay',
 'UZ': 'Uzbekistan',
 'VA': 'Vatican City',
 'VC': 'St. Vincent & Grenadines',
 'VE': 'Venezuela',
 'VG': 'British Virgin Islands',
 'VI': 'U.S. Virgin Islands',
 'VN': 'Vietnam',
 'VU': 'Vanuatu',
 'WF': 'Wallis & Futuna',
 'WS': 'Samoa',
 'XK': 'Kosovo',
 'YE': 'Yemen',
 'YT': 'Mayotte',
 'ZA': 'South Africa',
 'ZM': 'Zambia',
 'ZW': 'Zimbabwe'})
COUNTRIES_RU = {'AD': 'Андорра',
 'AE': 'ОАЭ',
 'AF': 'Афганистан',
 'AG': 'Антигуа и Барбуда',
 'AI': 'Ангилья',
 'AL': 'Албания',
 'AM': 'Армения',
 'AO': 'Ангола',
 'AQ': 'Антарктида',
 'AR': 'Аргентина',
 'AS': 'Американское Самоа',
 'AT': 'Австрия',
 'AU': 'Австралия',
 'AW': 'Аруба',
 'AX': 'Аландские о-ва',
 'AZ': 'Азербайджан',
 'BA': 'Босния и Герцеговина',
 'BB': 'Барбадос',
 'BD': 'Бангладеш',
 'BE': 'Бельгия',
 'BF': 'Буркина-Фасо',
 'BG': 'Болгария',
 'BH': 'Бахрейн',
 'BI': 'Бурунди',
 'BJ': 'Бенин',
 'BL': 'Сен-Бартелеми',
 'BM': 'Бермудские о-ва',
 'BN': 'Бруней',
 'BO': 'Боливия',
 'BQ': 'Бонэйр, Синт-Эстатиус и Саба',
 'BR': 'Бразилия',
 'BS': 'Багамы',
 'BT': 'Бутан',
 'BV': 'о-в Буве',
 'BW': 'Ботсвана',
 'BY': 'Беларусь',
 'BZ': 'Белиз',
 'CA': 'Канада',
 'CC': 'Кокосовые о-ва',
 'CD': 'Конго - Киншаса',
 'CF': 'Центрально-Африканская Республика',
 'CG': 'Конго - Браззавиль',
 'CH': 'Швейцария',
 'CI': 'Кот-д’Ивуар',
 'CK': 'о-ва Кука',
 'CL': 'Чили',
 'CM': 'Камерун',
 'CN': 'Китай',
 'CO': 'Колумбия',
 'CR': 'Коста-Рика',
 'CU': 'Куба',
 'CV': 'Кабо-Верде',
 'CW': 'Кюрасао',
 'CX': 'о-в Рождества',
 'CY': 'Кипр',
 'CZ': 'Чехия',
 'DE': 'Германия',
 'DJ': 'Джибути',
 'DK': 'Дания',
 'DM': 'Доминика',
 'DO': 'Доминиканская Республика',
 'DZ': 'Алжир',
 'EC': 'Эквадор',
 'EE': 'Эстония',
 'EG': 'Египет',
 'EH': 'Западная Сахара',
 'ER': 'Эритрея',
 'ES': 'Испания',
 'ET': 'Эфиопия',
 'FI': 'Финляндия',
 'FJ': 'Фиджи',
 'FK': 'Фолклендские о-ва',
 'FM': 'Федеративные Штаты Микронезии',
 'FO': 'Фарерские о-ва',
 'FR': 'Франция',
 'GA': 'Габон',
 'GB': 'Великобритания',
 'GD': 'Гренада',
 'GE': 'Грузия',
 'GF': 'Французская Гвиана',
 'GG': 'Гернси',
 'GH': 'Гана',
 'GI': 'Гибралтар',
 'GL': 'Гренландия',
 'GM': 'Гамбия',
 'GN': 'Гвинея',
 'GP': 'Гваделупа',
 'GQ': 'Экваториальная Гвинея',
 'GR': 'Греция',
 'GS': 'Южная Георгия и Южные Сандвичевы о-ва',
 'GT': 'Гватемала',
 'GU': 'Гуам',
 'GW': 'Гвинея-Бисау',
 'GY': 'Гайана',
 'HK': 'Гонконг (САР)',
 'HM': 'о-ва Херд и Макдональд',
 'HN': 'Гондурас',
 'HR': 'Хорватия',
 'HT': 'Гаити',
 'HU': 'Венгрия',
 'ID': 'Индонезия',
 'IE': 'Ирландия',
 'IL': 'Израиль',
 'IM': 'о-в Мэн',
 'IN': 'Индия',
 'IO': 'Британская территория в Индийском океане',
 'IQ': 'Ирак',
 'IR': 'Иран',
 'IS': 'Исландия',
 'IT': 'Италия',
 'JE': 'Джерси',
 'JM': 'Ямайка',
 'JO': 'Иордания',
 'JP': 'Япония',
 'KE': 'Кения',
 'KG': 'Киргизия',
 'KH': 'Камбоджа',
 'KI': 'Кирибати',
 'KM': 'Коморы',
 'KN': 'Сент-Китс и Невис',
 'KP': 'КНДР',
 'KR': 'Республика Корея',
 'KW': 'Кувейт',
 'KY': 'о-ва Кайман',
 'KZ': 'Казахстан',
 'LA': 'Лаос',
 'LB': 'Ливан',
 'LC': 'Сент-Люсия',
 'LI': 'Лихтенштейн',
 'LK': 'Шри-Ланка',
 'LR': 'Либерия',
 'LS': 'Лесото',
 'LT': 'Литва',
 'LU': 'Люксембург',
 'LV': 'Латвия',
 'LY': 'Ливия',
 'MA': 'Марокко',
 'MC': 'Монако',
 'MD': 'Молдова',
 'ME': 'Черногория',
 'MF': 'Сен-Мартен',
 'MG': 'Мадагаскар',
 'MH': 'Маршалловы о-ва',
 'MK': 'Северная Македония',
 'ML': 'Мали',
 'MM': 'Мьянма (Бирма)',
 'MN': 'Монголия',
 'MO': 'Макао (САР)',
 'MP': 'Северные Марианские о-ва',
 'MQ': 'Мартиника',
 'MR': 'Мавритания',
 'MS': 'Монтсеррат',
 'MT': 'Мальта',
 'MU': 'Маврикий',
 'MV': 'Мальдивы',
 'MW': 'Малави',
 'MX': 'Мексика',
 'MY': 'Малайзия',
 'MZ': 'Мозамбик',
 'NA': 'Намибия',
 'NC': 'Новая Каледония',
 'NE': 'Нигер',
 'NF': 'о-в Норфолк',
 'NG': 'Нигерия',
 'NI': 'Никарагуа',
 'NL': 'Нидерланды',
 'NO': 'Норвегия',
 'NP': 'Непал',
 'NR': 'Науру',
 'NU': 'Ниуэ',
 'NZ': 'Новая Зеландия',
 'OM': 'Оман',
 'PA': 'Панама',
 'PE': 'Перу',
 'PF': 'Французская Полинезия',
 'PG': 'Папуа — Новая Гвинея',
 'PH': 'Филиппины',
 'PK': 'Пакистан',
 'PL': 'Польша',
 'PM': 'Сен-Пьер и Микелон',
 'PN': 'о-ва Питкэрн',
 'PR': 'Пуэрто-Рико',
 'PS': 'Палестинские территории',
 'PT': 'Португалия',
 'PW': 'Палау',
 'PY': 'Парагвай',
 'QA': 'Катар',
 'RE': 'Реюньон',
 'RO': 'Румыния',
 'RS': 'Сербия',
 'RU': 'Россия',
 'RW': 'Руанда',
 'SA': 'Саудовская Аравия',
 'SB': 'Соломоновы о-ва',
 'SC': 'Сейшельские о-ва',
 'SD': 'Судан',
 'SE': 'Швеция',
 'SG': 'Сингапур',
 'SH': 'о-в Св. Елены',
 'SI': 'Словения',
 'SJ': 'Шпицберген и Ян-Майен',
 'SK': 'Словакия',
 'SL': 'Сьерра-Леоне',
 'SM': 'Сан-Марино',
 'SN': 'Сенегал',
 'SO': 'Сомали',
 'SR': 'Суринам',
 'SS': 'Южный Судан',
 'ST': 'Сан-Томе и Принсипи',
 'SV': 'Сальвадор',
 'SX': 'Синт-Мартен',
 'SY': 'Сирия',
 'SZ': 'Эсватини',
 'TC': 'Тёркс и Кайкос',
 'TD': 'Чад',
 'TF': 'Французские Южные территории',
 'TG': 'Того',
 'TH': 'Таиланд',
 'TJ': 'Таджикистан',
 'TK': 'Токелау',
 'TL': 'Восточный Тимор',
 'TM': 'Туркменистан',
 'TN': 'Тунис',
 'TO': 'Тонга',
 'TR': 'Турция',
 'TT': 'Тринидад и Тобаго',
 'TV': 'Тувалу',
 'TW': 'Тайвань',
 'TZ': 'Танзания',
 'UA': 'Украина',
 'UG': 'Уганда',
 'UM': 'Внешние малые о-ва (США)',
 'US': 'Соединенные Штаты',
 'UY': 'Уругвай',
 'UZ': 'Узбекистан',
 'VA': 'Ватикан',
 'VC': 'Сент-Винсент и Гренадины',
 'VE': 'Венесуэла',
 'VG': 'Виргинские о-ва (Великобритания)',
 'VI': 'Виргинские о-ва (США)',
 'VN': 'Вьетнам',
 'VU': 'Вануату',
 'WF': 'Уоллис и Футуна',
 'WS': 'Самоа',
 'XK': 'Косово',
 'YE': 'Йемен',
 'YT': 'Майотта',
 'ZA': 'Южно-Африканская Республика',
 'ZM': 'Замбия',
 'ZW': 'Зимбабве'}


def country_sources(code):
    """Public, country-sharded JSON feeds; URLs are assembled from validated ISO codes only."""
    if code not in COUNTRIES and code not in COUNTRIES_RU:
        return []
    return [
        (f"ProxyScrape {code}",
         f"https://raw.githubusercontent.com/ProxyScrape/free-proxy-list/main/proxies/countries/{code.lower()}/data.json",
         "json", "auto"),
        (f"Proxifly {code}",
         f"https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/{code}/data.json",
         "json", "auto"),
        (f"HProxy {code}",
         f"https://hproxy.com/api/proxy-list?format=json&country={code}", "json", "auto"),
        *[(f"Databay {code} {protocol.upper()}",
           f"https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/by-country/{code.lower()}/{protocol}.txt",
           "txt", protocol) for protocol in ("http", "socks4", "socks5")],
    ]


def country_name(code, language="en"):
    if not code:
        return "Неизвестно" if language == "ru" else "Unknown"
    names = COUNTRIES_RU if language == "ru" else COUNTRIES
    return names.get(code, ("Код " if language == "ru" else "Code ") + code)


def country_label(code, language="en"):
    return f"{country_name(code, language)} ({code})"

# Presentation-only strings: cache, JSON, protocol names and status machine values remain English.
RU_TEXT = {'All countries': 'Все страны',
 'Unknown': 'Неизвестно',
 'All protocols': 'Все протоколы',
 'All statuses': 'Все статусы',
 'Excellent': 'Отличный',
 'Good': 'Хороший',
 'Slow': 'Медленный',
 'Stale': 'Устарел',
 'Offline': 'Не работает',
 'Not checked': 'Не проверен',
 'Any duration': 'Любой срок',
 'At least 1 day': 'От 1 дня',
 'At least 7 days': 'От 7 дней',
 'At least 14 days': 'От 14 дней',
 'At least 30 days': 'От 30 дней',
 'COLLECT / VERIFY / STABILITY': 'СБОР / ПРОВЕРКА / СТАБИЛЬНОСТЬ',
 '⚙  Settings': '⚙  Настройки',
 '⬇  Updates': '⬇  Обновления',
 'Search': 'Поиск',
 'Country': 'Страна',
 'Protocol': 'Протокол',
 'Verification': 'Проверка',
 'Stability': 'Стабильность',
 '↻  Collect + verify': '↻  Собрать и проверить',
 '✓  Check more / selected': '✓  Проверить ещё / выделенные',
 'Stop': 'Стоп',
 'Checks per refresh:': 'Прокси за этап:',
 'Checks per stage:': 'Прокси за этап:',
 'Export TXT': 'Экспорт TXT',
 'Export CSV': 'Экспорт CSV',
 '⧉  Copy selected': '⧉  Копировать выбранные',
 '✓  Copy working': '✓  Копировать рабочие',
 '★  Toggle favorite': '★  В избранное / убрать',
 '✕  Clear search': '✕  Очистить поиск',
 'Current only': 'Только актуальные',
 'Hide outdated (keep ★)': 'Скрыть устаревшие (кроме ★)',
 '★  Favorites': '★  Избранное',
 '✓  Verified good only': '✓  Только проверенные хорошие',
 '⚡ Excellent only (≤ 800 ms)': '⚡ Только отличные (≤ 800 мс)',
 'Good: max latency, ms:': 'Хорошие: задержка до, мс:',
 'Double verification': 'Двойная проверка',
 'Proxy IP:PORT': 'Прокси IP:PORT',
 'Type': 'Тип',
 'City': 'Город',
 'Latency, ms': 'Задержка, мс',
 'Quality': 'Качество',
 'Checked': 'Проверено',
 'Availability': 'Наличие',
 'Sources': 'Источники',
 'Loading cache…': 'Загрузка базы…',
 'Click the address or copy icon to copy IP:PORT': 'Нажмите на адрес или значок, чтобы скопировать '
                                                   'IP:PORT',
 'Proxy Atlas · Settings': 'Proxy Atlas · Настройки',
 '⚙  Proxy Atlas Settings': '⚙  Настройки Proxy Atlas',
 'Collection and refresh': 'Сбор и обновление',
 'Display': 'Интерфейс',
 'Proxies in database': 'Прокси в базе',
 '0 = unlimited; favorites are retained.': '0 = без ограничений; избранное сохраняется.',
 'Checks per batch': 'Проверок за этап',
 '1 to 5000; independent of database size.': 'От 1 до 5000 за этап; с автоматической проверкой все прокси проверяются по очереди.',
 'Refresh interval (min)': 'Интервал обновления (мин)',
 '5 to 1440 minutes while the app is running.': 'От 5 до 1440 минут, пока программа работает.',
 'Source timeout (sec)': 'Ожидание источника (сек)',
 'For each public proxy list download.': 'Для загрузки каждого открытого списка прокси.',
 'Automatically refresh lists': 'Обновлять списки автоматически',
 'The first collection still runs for an empty cache.': 'При пустой базе первый сбор запускается '
                                                        'автоматически.',
 'Proxy timeout (sec)': 'Ожидание прокси (сек)',
 'Overall timeout per connection and request.': 'Общее время ожидания подключения и запроса.',
 'Parallel checks': 'Параллельных проверок',
 '1 to 32. Higher settings increase network load.': 'От 1 до 32. Большие значения увеличивают нагрузку '
                                                    'на сеть.',
 'Good up to (ms)': 'Хорошие до (мс)',
 'Uses the slower of two successful checks.': 'Учитывается более медленная из двух успешных проверок.',
 'Check freshness (min)': 'Актуальность проверки (мин)',
 'Checks older than this are stale.': 'Более старые проверки считаются устаревшими.',
 'Verify after collection': 'Проверять после сбора',
 'Verify all collected automatically': 'Автоматически проверить все найденные',
 'Unverified proxies are shown before checking': 'Новые прокси видны сразу, проверка идёт в фоне',
 'Continue in batches until every eligible proxy is checked. Stop cancels the queue.': 'Партиями до завершения списка; «Стоп» отменяет очередь. Большая база может проверяться долго.',
 'Manual verification remains available.': 'Ручная проверка остаётся доступной.',
 'Verify selected country only': 'Проверять только выбранную страну',
 'All countries does not restrict by country.': 'Вариант «Все страны» не ограничивает проверку.',
 'Show only good and excellent': 'Показывать только хорошие и отличные',
 'Hides unverified, slow and offline proxies.': 'Скрывает непроверенные, медленные и нерабочие прокси.',
 'Show only excellent': 'Показывать только отличные',
 'Hide outdated except favorites': 'Скрывать устаревшие, кроме избранных',
 'Hides old checks and archived proxies; starred ones stay visible. Unverified new proxies remain visible.': 'Скрывает старые проверки и пропавшие из источников адреса, но оставляет избранные. Новые непроверенные прокси остаются видны.',
 'Two successful checks with up to 800 ms latency.': 'Две успешные проверки с задержкой до 800 мс.',
 'Close button sends app to tray': 'Закрытие сворачивает в трей',
 'Collection and checking continue in background.': 'Сбор и проверка продолжаются в фоне.',
 'Minimize button sends app to tray': 'Сворачивание убирает в трей',
 'Use the tray icon to reopen the app or quit.': 'Через значок в трее можно открыть программу или '
                                                 'выйти.',
 'Stability filter is in the main window. Duration is based on successful checks, not source age.': 'Фильтр '
                                                                                                    'стабильности '
                                                                                                    'находится '
                                                                                                    'в '
                                                                                                    'главном '
                                                                                                    'окне. '
                                                                                                    'Срок '
                                                                                                    'определяется '
                                                                                                    'успешными '
                                                                                                    'проверками, '
                                                                                                    'а '
                                                                                                    'не '
                                                                                                    'возрастом '
                                                                                                    'источника.',
 'Cancel': 'Отмена',
 'Save': 'Сохранить',
 'Language': 'Язык',
 'Choose the interface language. The change takes effect immediately.': 'Выберите язык интерфейса. '
                                                                        'Изменение применяется сразу '
                                                                        'после сохранения.',
 'Proxy Atlas · Updates': 'Proxy Atlas · Обновления',
 'Place an update ZIP in UPDATE or select it here. The package is installed on restart after version and SHA-256 checks.': 'Поместите '
                                                                                                                           'ZIP '
                                                                                                                           'с '
                                                                                                                           'обновлением '
                                                                                                                           'в '
                                                                                                                           'папку '
                                                                                                                           'UPDATE '
                                                                                                                           'или '
                                                                                                                           'выберите '
                                                                                                                           'его '
                                                                                                                           'здесь. '
                                                                                                                           'Пакет '
                                                                                                                           'установится '
                                                                                                                           'после '
                                                                                                                           'перезапуска '
                                                                                                                           'и '
                                                                                                                           'проверки '
                                                                                                                           'версии '
                                                                                                                           'и '
                                                                                                                           'SHA-256.',
 '📁  Select update ZIP': '📁  Выбрать ZIP обновления',
 'Download from a direct HTTPS URL': 'Загрузить по прямой HTTPS-ссылке',
 'ZIP SHA-256 (64 characters from a trusted source)': 'SHA-256 ZIP (64 символа из доверенного '
                                                      'источника)',
 'No update server is configured: provide a URL and SHA-256.': 'Сервер обновлений не настроен: укажите '
                                                               'URL и SHA-256.',
 '⬇  Download update': '⬇  Загрузить обновление',
 'Downloading and verifying ZIP…': 'Загрузка и проверка ZIP…',
 'Update queued in UPDATE; installed on next launch': 'Обновление в UPDATE; установится при следующем '
                                                      'запуске',
 'Package queued in UPDATE; installed on next launch.': 'Пакет в UPDATE; установится при следующем '
                                                        'запуске.',
 'Could not download update': 'Не удалось загрузить обновление',
 '⧉  Copy IP:PORT': '⧉  Копировать IP:PORT',
 '⧉  Copy with protocol': '⧉  Копировать с протоколом',
 'Copy selection': 'Копировать выделенные',
 '★  Favorite: add / remove': '★  Добавить / убрать из избранного',
 '✓  Verify selected': '✓  Проверить выделенные',
 'Select a proxy first': 'Сначала выберите прокси',
 'No verified working proxies match the current filter': 'Нет проверенных рабочих прокси по текущему '
                                                         'фильтру',
 'Wait for the current operation to finish': 'Дождитесь завершения текущей операции',
 'No proxies are awaiting checks; refresh the lists later': 'Нет прокси для проверки; обновите списки '
                                                            'позже',
 'Stopping after current checks finish…': 'Остановка после завершения текущих проверок…',
 'No proxies to export': 'Нет прокси для экспорта',
 'Sources unavailable. Previous cache is retained.': 'Источники недоступны. Старая база сохранена.',
 'Settings saved; new checks use the updated values': 'Настройки сохранены; новые проверки используют '
                                                      'заданные параметры.',
 'Could not load settings; using defaults:': 'Не удалось загрузить настройки; используются значения по '
                                             'умолчанию:',
 'Could not save settings:': 'Не удалось сохранить настройки:',
 'Could not save database:': 'Не удалось сохранить базу:',
 'Could not load cache:': 'Не удалось загрузить кэш:',
 'Could not load stability history:': 'Не удалось загрузить историю стабильности:',
 'Could not save stability history:': 'Не удалось сохранить историю стабильности:',
 'Could not load favorites:': 'Не удалось загрузить избранное:',
 'Could not save favorites:': 'Не удалось сохранить избранное:',
 'Copied:': 'Скопировано:',
 'with protocol': 'с протоколом',
 'Clipboard unavailable:': 'Буфер обмена недоступен:',
 'Added to favorites': 'Добавлено в избранное',
 'Removed from favorites': 'Убрано из избранного',
 'Loading': 'Загрузка',
 'Collected:': 'Собрано:',
 'Good:': 'Хороших:',
 'Awaiting check:': 'Ожидают проверки:',
 'Shown:': 'Показано:',
 'Updated:': 'Обновлено:',
 'In lists': 'В списках',
 'Archived': 'Архив',
 'days': 'дн.',
 'Copy failed:': 'Ошибка копирования:',
 'Export failed:': 'Ошибка экспорта:',
 'Double verification:': 'Двойная проверка:',
 'Error': 'Ошибка',
 'UAE': 'ОАЭ',
 'Argentina': 'Аргентина',
 'Austria': 'Австрия',
 'Australia': 'Австралия',
 'Belgium': 'Бельгия',
 'Bulgaria': 'Болгария',
 'Brazil': 'Бразилия',
 'Belarus': 'Беларусь',
 'Canada': 'Канада',
 'Switzerland': 'Швейцария',
 'China': 'Китай',
 'Czechia': 'Чехия',
 'Germany': 'Германия',
 'Denmark': 'Дания',
 'Estonia': 'Эстония',
 'Spain': 'Испания',
 'Finland': 'Финляндия',
 'France': 'Франция',
 'United Kingdom': 'Великобритания',
 'Greece': 'Греция',
 'Hong Kong': 'Гонконг',
 'Hungary': 'Венгрия',
 'Indonesia': 'Индонезия',
 'Ireland': 'Ирландия',
 'Israel': 'Израиль',
 'India': 'Индия',
 'Italy': 'Италия',
 'Japan': 'Япония',
 'South Korea': 'Южная Корея',
 'Kazakhstan': 'Казахстан',
 'Lithuania': 'Литва',
 'Latvia': 'Латвия',
 'Moldova': 'Молдова',
 'Mexico': 'Мексика',
 'Malaysia': 'Малайзия',
 'Netherlands': 'Нидерланды',
 'Norway': 'Норвегия',
 'New Zealand': 'Новая Зеландия',
 'Philippines': 'Филиппины',
 'Poland': 'Польша',
 'Portugal': 'Португалия',
 'Romania': 'Румыния',
 'Serbia': 'Сербия',
 'Russia': 'Россия',
 'Saudi Arabia': 'Саудовская Аравия',
 'Sweden': 'Швеция',
 'Singapore': 'Сингапур',
 'Slovakia': 'Словакия',
 'Thailand': 'Таиланд',
 'Turkey': 'Турция',
 'Taiwan': 'Тайвань',
 'Ukraine': 'Украина',
 'United States': 'США',
 'Vietnam': 'Вьетнам',
 'South Africa': 'ЮАР',
 'Online': 'В сети',
 'Some sources could not be loaded:': 'Не удалось загрузить некоторые источники:',
 'working proxies': 'рабочие прокси',
 'No history': 'Нет истории',
 'First check': 'Первая проверка',
 'Under 1 day': 'Меньше суток',
 'Stability is based on successful checks; no history means too few observations.':
     'Стабильность — история успешных проверок; «Нет истории» означает недостаточно данных.',
 'Country sources are prioritized when a country is selected.':
     'При выборе страны сначала загружаются списки именно этой страны.',
 'Source catalog': 'Каталог источников',
 'Add public TXT/JSON list URLs. Country search works for any selected country.': 'Добавляйте прямые ссылки на TXT/JSON-списки. Поиск по стране работает для любой страны.',
 'Name': 'Название', 'URL': 'Ссылка', 'Format': 'Формат',
 'Add source': 'Добавить источник', 'Remove selected': 'Удалить выбранный',
 'Source changes are saved immediately. Existing proxy data remains intact.': 'Изменения источников сохраняются сразу. База и избранное не затрагиваются.',
 'Select a source to remove.': 'Выберите источник для удаления.',
 'Remove this source?': 'Удалить этот источник?',
 'Source saved. Refresh to collect from it.': 'Источник сохранён. Запустите сбор, чтобы получить прокси.',
 'Source removed. Existing proxy history is retained.': 'Источник удалён. История прокси сохранена.',
 'Up to 60 HTTPS direct TXT/JSON feeds; ordinary HTML websites cannot be parsed.': 'До 60 прямых HTTPS-ссылок на TXT/JSON. Обычные HTML-сайты не поддерживаются.',
 'Each source URL must be unique': 'Адрес источника уже добавлен',
 'Use a direct public HTTPS URL without credentials': 'Нужна прямая публичная HTTPS-ссылка без логина и пароля',
 'Local hosts cannot be source URLs': 'Локальные адреса не подходят для источников',
 'Only public source hosts are allowed': 'Для источников разрешены только публичные адреса',
 'Choose TXT/JSON and a valid protocol': 'Выберите TXT/JSON и корректный протокол',
 'Source name must be 1-60 characters': 'Название источника должно содержать от 1 до 60 символов'}
QUALITY_NAMES = ("All statuses", "Excellent", "Good", "Slow", "Stale", "Offline", "Not checked")
RU_QUALITY = {RU_TEXT[k]: k for k in QUALITY_NAMES}
RU_STABILITY = {RU_TEXT[k]: k for k in STABILITY_OPTIONS}


def translate(label, language="en"):
    return RU_TEXT.get(label, label) if language == "ru" else label


PROTOCOLS = {"http", "https", "socks4", "socks5"}
RECORD_RE = re.compile(r"^\s*(?:(https?|socks[45])://)?(\[[0-9a-fA-F:.]+\]|[0-9.]+):([0-9]{1,5})\s*$", re.I)


def valid_host(host: str) -> str | None:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        # Public IPs only. Prevent fetching lists from causing private-network scanning.
        return ip.compressed if ip.is_global else None
    except ValueError:
        return None


def make_record(protocol, ip, port, country="", city="", latency=None, source="", ssl_capable=False):
    protocol = str(protocol or "").lower().strip()
    if protocol not in PROTOCOLS:
        return None
    ip = valid_host(str(ip or ""))
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if ip is None or not 1 <= port <= 65535:
        return None
    code = str(country or "").upper().strip()
    if not re.fullmatch(r"[A-Z]{2}", code) or code == "ZZ":
        code = ""
    try:
        latency = round(float(latency)) if latency is not None else None
        if latency is not None and not 0 <= latency < 600_000:
            latency = None
    except (TypeError, ValueError, OverflowError):
        latency = None
    return {
        "key": f"{protocol}|{ip}|{port}", "protocol": protocol, "ip": ip, "port": port,
        "country": code, "city": str(city or "").strip()[:100], "latency": latency,
        "status": "Not checked", "checked": "", "sources": [source] if source else [],
        "ssl": bool(ssl_capable), "favorite": False, "archived": False, "confirmed": 0,
        "streak_started": "", "streak_last": "", "streak_checks": 0,
    }


def record_from_json(item, source):
    if not isinstance(item, dict):
        return None
    geo = item.get("geolocation") or item.get("geo") or {}
    if not isinstance(geo, dict):
        geo = {}
    country = item.get("country_code") or item.get("country") or geo.get("country") or ""
    if isinstance(country, dict):
        country = country.get("iso_code") or country.get("code") or ""
    city = item.get("city") or geo.get("city") or ""
    if isinstance(city, dict):
        city = city.get("names", {}).get("en", "") or city.get("name", "")
    protocol = item.get("protocol")
    ip = item.get("ip") or item.get("host") or item.get("address")
    port = item.get("port")
    if not ip and item.get("ip_port"):
        parsed_ip = parse_text_record(str(item["ip_port"]), "http", source)
        if parsed_ip:
            ip, port = parsed_ip["ip"], parsed_ip["port"]
    if protocol is None and isinstance(item.get("protocols"), list):
        protocol = item["protocols"][0] if item["protocols"] else None
    if not ip or not port:
        candidate = item.get("proxy") or item.get("url") or ""
        parsed = parse_text_record(str(candidate), "auto", source)
        if parsed:
            protocol, ip, port = parsed["protocol"], parsed["ip"], parsed["port"]
    ssl_capable = item.get("ssl") is True or item.get("https") is True
    # ProxyScrape's HTTPS shard is an HTTP proxy supporting HTTPS CONNECT.
    # Display it as HTTPS, not as a TLS-wrapped connection to the proxy itself.
    if protocol == "http" and ssl_capable:
        protocol = "https"
    return make_record(
        protocol, ip, port,
        country, city,
        item.get("latency_ms"), source, ssl_capable,
    )


def parse_text_record(line, fallback_protocol, source):
    line = line.strip()
    match = RECORD_RE.fullmatch(line)
    if not match:
        return None
    protocol = (match.group(1) or fallback_protocol).lower()
    return make_record(protocol, match.group(2), match.group(3), source=source)


def parse_payload(payload: bytes, kind: str, fallback_protocol: str, source: str):
    if kind == "json":
        content = json.loads(payload)
        if isinstance(content, dict):
            content = content.get("proxies") or content.get("data") or []
        if not isinstance(content, list):
            raise ValueError("Expected a JSON array of proxies")
        records = []
        for item in content:
            if not isinstance(item, dict):
                continue
            protocols = item.get("protocols")
            if isinstance(protocols, list) and protocols:
                for protocol in protocols:
                    row = record_from_json({**item, "protocol": protocol}, source)
                    if row is not None:
                        records.append(row)
            else:
                row = record_from_json(item, source)
                if row is not None:
                    records.append(row)
        return records
    return [r for line in payload.decode("utf-8-sig", errors="replace").splitlines()
            if (r := parse_text_record(line, fallback_protocol, source)) is not None]


def merge_records(current: dict, incoming: dict):
    old = current.get(incoming["key"])
    if old is None:
        current[incoming["key"]] = incoming
        return
    for source in incoming["sources"]:
        if source not in old["sources"]:
            old["sources"].append(source)
    if not old["country"] and incoming["country"]:
        old["country"] = incoming["country"]
    if not old["city"] and incoming["city"]:
        old["city"] = incoming["city"]
    if old["latency"] is None and incoming["latency"] is not None:
        old["latency"] = incoming["latency"]
    old["ssl"] = old["ssl"] or incoming["ssl"]


def validate_source(source):
    """Accept only public HTTPS file/API endpoints; no credentials or local addresses."""
    if len(source) != 4:
        raise ValueError("Expected name | HTTPS URL | txt/json | protocol")
    name, url, kind, protocol = (str(value).strip() for value in source)
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    if not name or len(name) > 60 or "|" in name or "\n" in name:
        raise ValueError("Source name must be 1-60 characters")
    if (not 1 <= len(url) <= 1500 or parsed.scheme.lower() != "https" or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or any(c in url for c in "|\r\n\t ")):
        raise ValueError("Use a direct public HTTPS URL without credentials")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        if (hostname.lower() in ("localhost", "localhost.localdomain")
                or hostname.lower().endswith((".localhost", ".local", ".internal"))):
            raise ValueError("Local hosts cannot be source URLs")
    else:
        if not ip.is_global:
            raise ValueError("Only public source hosts are allowed")
    if kind not in ("txt", "json") or protocol not in ("auto", *PROTOCOLS):
        raise ValueError("Choose TXT/JSON and a valid protocol")
    if kind == "txt" and protocol == "auto":
        # Prefixes such as socks5://ip:port are fine; unprefixed lines are skipped.
        pass
    return name, url, kind, protocol


def save_sources(sources, path=None):
    """Save sources atomically without touching cache, favorites or settings."""
    target = path or SOURCES_PATH
    if len(sources) > MAX_SOURCES:
        raise ValueError(f"Up to {MAX_SOURCES} sources can be configured")
    validated = [validate_source(entry) for entry in sources]
    if len({entry[1] for entry in validated}) != len(validated):
        raise ValueError("Each source URL must be unique")
    text = ("# name | HTTPS URL | json/txt | auto/http/https/socks4/socks5\n"
            "# Use a direct list/API link, not a regular web page.\n"
            + SOURCE_MIGRATION_MARKER + "\n"
            + "\n".join(" | ".join(row) for row in validated) + "\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def load_sources():
    ROOT.mkdir(parents=True, exist_ok=True)
    if not SOURCES_PATH.exists():
        save_sources(SOURCES)
    else:
        text = SOURCES_PATH.read_text(encoding="utf-8-sig")
        if SOURCE_MIGRATION_MARKER not in text:
            # Existing users may have edited sources.txt; keep every original line
            # and append only previously unavailable default feeds, once.
            existing_urls = {part.strip() for line in text.splitlines()
                             for part in line.split("|")[1:2]}
            additions = [item for item in SOURCES[LEGACY_SOURCE_COUNT:]
                         if item[1] not in existing_urls]
            with SOURCES_PATH.open("a", encoding="utf-8") as stream:
                stream.write("\n" + SOURCE_MIGRATION_MARKER + "\n")
                stream.writelines(" | ".join(row) + "\n" for row in additions)
    result = []
    seen = set()
    for line in SOURCES_PATH.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            row = validate_source(line.split("|"))
        except ValueError:
            continue
        if row[1] not in seen:
            seen.add(row[1])
            result.append(row)
    return result[:MAX_SOURCES]


def source_country_hint(source):
    """Only publisher-documented country feeds may label otherwise unknown rows."""
    name, url, kind, protocol = source
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path
    match = None
    if host == "raw.githubusercontent.com":
        match = (re.fullmatch(r"/databay-labs/free-proxy-list/master/by-country/([a-z]{2})/(?:http|socks4|socks5)\.txt", path)
                 or re.fullmatch(r"/proxyscrape/free-proxy-list/main/proxies/countries/([a-z]{2})/data\.json", path, re.I)
                 or re.fullmatch(r"/proxifly/free-proxy-list/main/proxies/countries/([A-Z]{2})/data\.json", path))
    if host == "hproxy.com" and path == "/api/proxy-list" and kind == "json":
        from urllib.parse import parse_qs
        query = parse_qs(parsed.query)
        codes = query.get("country", [])
        if len(codes) == 1 and re.fullmatch(r"[A-Z]{2}", codes[0]):
            return codes[0]
    if match:
        code = match.group(1).upper()
        return code if code in COUNTRIES or code in COUNTRIES_RU else None
    return None


def fetch_source(source, timeout=FETCH_TIMEOUT):
    name, url, kind, protocol = source
    request = Request(url, headers={"User-Agent": "ProxyAtlas/1.0 (public proxy list reader)",
                                    "Accept": "application/json,text/plain,*/*"})
    with urlopen(request, timeout=timeout) as response:
        if response.geturl().split(":", 1)[0] != "https":
            raise ValueError("Source redirected to insecure HTTP")
        payload = response.read(MAX_RESPONSE_BYTES + 1)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("Source list exceeded 24 MB limit")
    records = parse_payload(payload, kind, protocol, name)
    country_hint = source_country_hint(source)
    if country_hint:
        for record in records:
            if not record["country"]:
                record["country"] = country_hint
    return name, records


def set_deadline(sock, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Check timed out")
    sock.settimeout(remaining)


def recv_exact(sock, count, deadline):
    result = bytearray()
    while len(result) < count:
        set_deadline(sock, deadline)
        part = sock.recv(count - len(result))
        if not part:
            raise OSError("Connection closed")
        result.extend(part)
    return bytes(result)


def recv_headers(sock, deadline):
    # Read byte-wise to leave any subsequent TLS handshake data in the socket.
    buffer = bytearray()
    while not buffer.endswith(b"\r\n\r\n"):
        if len(buffer) >= 8192:
            raise OSError("HTTP headers too long")
        buffer.extend(recv_exact(sock, 1, deadline))
    return bytes(buffer)


def read_example_page(sock, deadline):
    data = bytearray()
    while len(data) < MAX_REPLY_BYTES:
        set_deadline(sock, deadline)
        part = sock.recv(min(4096, MAX_REPLY_BYTES - len(data)))
        if not part:
            break
        data.extend(part)
        if b"Example Domain" in data and b"\r\n\r\n" in data:
            break
    header, sep, body = bytes(data).partition(b"\r\n\r\n")
    if not sep or not re.match(rb"^HTTP/1\.[01] 200(?:\s|$)", header.split(b"\r\n", 1)[0]):
        raise OSError("Test page did not return HTTP 200")
    if b"Example Domain" not in body:
        raise OSError("Test page content could not be verified")


def check_proxy(row, timeout=TEST_TIMEOUT):
    """Validate real HTTP response and page marker; HTTPS also validates TLS cert."""
    started = time.monotonic()
    deadline = started + timeout
    try:
        with socket.create_connection((row["ip"], row["port"]), timeout=timeout) as sock:
            set_deadline(sock, deadline)
            protocol = row["protocol"]
            if protocol == "https":
                sock.sendall((f"CONNECT {TEST_HOST}:443 HTTP/1.1\r\nHost: {TEST_HOST}:443\r\n"
                              "Proxy-Connection: close\r\n\r\n").encode("ascii"))
                if not re.match(rb"^HTTP/1\.[01] 200(?:\s|$)",
                                recv_headers(sock, deadline).split(b"\r\n", 1)[0]):
                    raise OSError("CONNECT not confirmed")
                context = ssl.create_default_context()
                set_deadline(sock, deadline)
                with context.wrap_socket(sock, server_hostname=TEST_HOST) as secured:
                    secured.sendall((f"GET / HTTP/1.1\r\nHost: {TEST_HOST}\r\n"
                                     "Connection: close\r\n\r\n").encode("ascii"))
                    read_example_page(secured, deadline)
            else:
                if protocol == "socks5":
                    sock.sendall(b"\x05\x01\x00")
                    if recv_exact(sock, 2, deadline) != b"\x05\x00":
                        raise OSError("SOCKS5 requires authentication or is unavailable")
                    host = TEST_HOST.encode("ascii")
                    sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + b"\x00\x50")
                    reply = recv_exact(sock, 4, deadline)
                    if reply[0] != 5 or reply[1] != 0:
                        raise OSError("SOCKS5 refused connection")
                    if reply[3] == 1:
                        recv_exact(sock, 6, deadline)
                    elif reply[3] == 4:
                        recv_exact(sock, 18, deadline)
                    elif reply[3] == 3:
                        recv_exact(sock, recv_exact(sock, 1, deadline)[0] + 2, deadline)
                    else:
                        raise OSError("Invalid SOCKS5 response")
                elif protocol == "socks4":
                    sock.sendall(b"\x04\x01\x00\x50\x00\x00\x00\x01\x00" +
                                 TEST_HOST.encode("ascii") + b"\x00")
                    if recv_exact(sock, 8, deadline)[1] != 0x5A:
                        raise OSError("SOCKS4 refused connection")
                path = f"http://{TEST_HOST}/" if protocol == "http" else "/"
                set_deadline(sock, deadline)
                sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {TEST_HOST}\r\n"
                              "Connection: close\r\n\r\n").encode("ascii"))
                read_example_page(sock, deadline)
        return "Online", round((time.monotonic() - started) * 1000)
    except (OSError, ValueError, ssl.SSLError):
        return "Offline", None


def verify_proxy(row, timeout=TEST_TIMEOUT):
    """Only confirm after two independent end-to-end connections."""
    first, latency1 = check_proxy(row, timeout=timeout)
    if first != "Online":
        return first, None
    second, latency2 = check_proxy(row, timeout=timeout)
    if second != "Online":
        return "Offline", None
    return "Online", max(latency1, latency2)


def freshness(row, now=None, max_age_seconds=CHECK_MAX_AGE_SECONDS):
    if row.get("archived"):
        return False
    try:
        checked = datetime.fromisoformat(row.get("checked", ""))
        age = ((now or datetime.now()) - checked).total_seconds()
        return 0 <= age <= max_age_seconds
    except (TypeError, ValueError):
        return False


def quality_of(row, threshold_ms=DEFAULT_GOOD_MS, now=None, max_age_seconds=CHECK_MAX_AGE_SECONDS):
    if row["status"] == "Not checked":
        return "Not checked"
    if not freshness(row, now, max_age_seconds):
        return "Stale"
    if row["status"] != "Online":
        return row["status"]
    if row.get("confirmed", 0) < 2:
        return "Stale"
    latency = row.get("latency")
    if latency is None:
        return "Stale"
    if latency <= EXCELLENT_MS:
        return "Excellent"
    if latency <= threshold_ms:
        return "Good"
    return "Slow"


def is_outdated(row, quality=None):
    """An archived entry or a stale verification is outdated, not a new untested entry."""
    return bool(row.get("archived")) or (quality if quality is not None else quality_of(row)) == "Stale"


def url_for(row):
    host = f"[{row['ip']}]" if ":" in row["ip"] else row["ip"]
    # https means HTTPS-capable HTTP CONNECT; actual proxy URL remains http://.
    scheme = "http" if row["protocol"] == "https" else row["protocol"]
    return f"{scheme}://{host}:{row['port']}"


def proxy_address(row):
    """Human-friendly IP:PORT, with IPv6 brackets."""
    host = f"[{row['ip']}]" if ":" in row["ip"] else row["ip"]
    return f"{host}:{row['port']}"


def favorite_snapshot(row):
    """Store only validated proxy metadata, not an arbitrary downloaded record."""
    return {key: row[key] for key in ("protocol", "ip", "port", "country", "city")}


def load_favorites_file(path=FAVORITES_PATH):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Invalid favorites format")
    result = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        row = make_record(entry.get("protocol"), entry.get("ip"), entry.get("port"),
                          entry.get("country"), entry.get("city"))
        if row:
            row["favorite"], row["archived"] = True, True
            result[row["key"]] = row
    return result


def write_favorites_file(rows, path=FAVORITES_PATH):
    """Atomic synchronous write: a click isn't lost when the app closes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps([favorite_snapshot(row) for row in rows],
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def searchable(row):
    code = row["country"]
    fields = [row["ip"], str(row["port"]), row["protocol"], code,
              COUNTRIES.get(code, "Unknown"), row["city"], row["status"],
              " ".join(row["sources"]), url_for(row), proxy_address(row)]
    return " ".join(fields).casefold()


class LocalizedTrayController(TrayController):
    def __init__(self, events, icon_path, language="en"):
        super().__init__(events, icon_path)
        self.language = language

    def show(self):
        if self.icon is not None:
            return True
        try:
            from PIL import Image
            import pystray
            image = Image.open(self.icon_path).convert("RGBA")
            ru = self.language == "ru"
            self.icon = pystray.Icon(
                "proxy_atlas", image, "Proxy Atlas — в фоновом режиме" if ru else
                "Proxy Atlas — running in background",
                pystray.Menu(
                    pystray.MenuItem("Открыть Proxy Atlas" if ru else "Open Proxy Atlas",
                                     lambda *_: self.events.put(("tray_show", None)), default=True),
                    pystray.MenuItem("Обновить прокси" if ru else "Refresh proxies",
                                     lambda *_: self.events.put(("tray_refresh", None))),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Полностью выйти" if ru else "Quit completely",
                                     lambda *_: self.events.put(("tray_exit", None))),
                ),
            )
            self.icon.run_detached()
            return True
        except Exception:
            self.icon = None
            return False


class App:
    BG = "#100b09"
    PANEL = "#24150f"
    FG = "#fff4e8"
    MUTED = "#d3b29a"
    ACCENT = "#ff8a18"
    BORDER = "#5d301b"
    FIELD = "#160e0a"

    def __init__(self, root):
        self.root = root
        self.root.title(f"Proxy Atlas {APP_VERSION} · working proxies")
        try:
            if sys.platform == "win32":
                self.root.iconbitmap(str(ICON_PATH))
        except tk.TclError:
            pass
        self.root.geometry("1360x820")
        self.root.minsize(1020, 620)
        self.settings_error = ""
        try:
            self.settings = load_settings_file(SETTINGS_PATH)
        except (ValueError, OSError, TypeError) as exc:
            self.settings = DEFAULT_SETTINGS.copy()
            self.settings_error = f"Could not load settings; using defaults: {exc}"
        self.settings_window = None
        self.updates_window = None
        self._closing = False
        self._tray = LocalizedTrayController(None, TRAY_IMAGE, self.settings["language"])
        self.last_auto_attempt = 0.0
        self.root.configure(bg=self.BG)
        self.events = queue.Queue()
        self._tray.events = self.events
        self.records = {}
        self.visible = []
        self.busy = False
        self.checking = False
        self.stop_checks = threading.Event()
        self.render_after = None
        self.batch_after = None
        self.start_after = None
        self.minimize_after = None
        self.country_refresh_after = None
        self.pending_country = None
        self.cache_lock = threading.Lock()
        self.cache_generation = 0
        self.last_refresh = ""
        self.auto_on = tk.BooleanVar(value=self.settings["auto_refresh"])
        self.search_var = tk.StringVar()
        self.country_var = tk.StringVar(value="All countries")
        # Search has its own entry *inside* the dropdown. The visible country
        # selector always shows the committed country; typing never changes it.
        self._country_choices = []
        self._country_popup = None
        self._country_search_var = tk.StringVar()
        # Covers typing, Ctrl+V, and context-menu paste consistently.
        self._country_search_var.trace_add("write", lambda *_: self._update_country_popup())
        self._country_popup_matches = []
        self.proto_var = tk.StringVar(value="All protocols")
        self.status_var = tk.StringVar(value="All statuses")
        self.count_var = tk.StringVar(value=str(self.settings["checks_per_batch"]))
        self.only_good = tk.BooleanVar(value=self.settings["filter_good"])
        self.only_excellent = tk.BooleanVar(value=self.settings["filter_excellent"])
        self.good_ms = tk.StringVar(value=str(self.settings["good_ms"]))
        self.auto_label = tk.StringVar()
        self.update_auto_label()
        self.checked_this_collection = 0
        self.collection_limit = 0
        self.auto_pending_keys = set()
        self.auto_total = 0
        self.only_favorites = tk.BooleanVar(value=False)
        self.only_current = tk.BooleanVar(value=False)
        self.hide_outdated_except_favorites = tk.BooleanVar(
            value=self.settings["hide_outdated_except_favorites"])
        self.stability_var = tk.StringVar(value="Any duration")
        self.history = {}
        self.history_path = ROOT / "history.json"
        self.last_star_click = ("", 0)
        self.context_key = None
        self.build_ui()
        self.retranslate_ui()
        if self.settings_error:
            self.set_message(self.settings_error)
        self.load_cache()
        self.load_history()
        self.load_favorites()
        self.update_countries()
        self.refresh_view()
        self.poll_after = self.root.after(80, self.poll_events)
        self.auto_after = self.root.after(10_000, self.auto_refresh_tick)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Unmap>", self.on_unmap, add="+")

    def t(self, text):
        return translate(text, self.settings["language"])

    def country_code(self):
        value = self.country_var.get()
        if value in ("All countries", RU_TEXT["All countries"]):
            return None
        if value in ("Unknown", RU_TEXT["Unknown"]):
            return ""
        match = re.search(r"\(([A-Z]{2})\)$", value)
        if match:
            return match.group(1)
        # Older 1.5.x selection labels used "UA — Ukraine".
        return value[:2] if re.match(r"^[A-Z]{2}\s+[—-]", value) else None

    def quality_choice(self):
        return RU_QUALITY.get(self.status_var.get(), self.status_var.get())

    def searchable_ui(self, row):
        code = row.get("country", "")
        aliases = {"US": "США", "AE": "ОАЭ", "RU": "РФ", "UA": "Украина"}
        return (searchable(row) + " " + country_name(code, self.settings["language"]).casefold()
                + " " + aliases.get(code, "").casefold()
                + " " + self.t(self.quality(row)).casefold())

    def stability_days(self):
        choice = RU_STABILITY.get(self.stability_var.get(), self.stability_var.get())
        return STABILITY_OPTIONS.get(choice, 0)

    def protocol_choice(self):
        val = self.proto_var.get()
        return "all protocols" if val in ("All protocols", RU_TEXT["All protocols"]) else val.lower()

    def _translate_widgets(self, parent):
        """Translate static widget labels; remember their English original for toggling back."""
        for widget in parent.winfo_children():
            try:
                options = widget.configure()
                if "text" in options and ("textvariable" not in options or not widget.cget("textvariable")):
                    if not hasattr(widget, "_atlas_english_text"):
                        widget._atlas_english_text = widget.cget("text")
                    widget.configure(text=self.t(widget._atlas_english_text))
            except (tk.TclError, AttributeError):
                pass
            self._translate_widgets(widget)

    def retranslate_ui(self):
        # A language change may rename countries; reopen the dropdown afterwards.
        self._close_country_popup()
        # Preserve selected filters by their canonical, language-neutral meanings.
        country_code = self.country_code()
        status = self.quality_choice()
        duration = self.stability_days()
        protocol = self.protocol_choice()
        self._translate_widgets(self.root)
        if hasattr(self, "_desktop_badge"):
            self._desktop_badge.configure(text=(f"●  ПРОГРАММА  ·  v{APP_VERSION}" if self.settings["language"] == "ru"
                                          else f"●  DESKTOP  ·  v{APP_VERSION}"))
        self.root.title(f"Proxy Atlas {APP_VERSION} · " + self.t("working proxies"))
        self.update_auto_label()
        self._tray.language = self.settings["language"]
        for col, heading in zip(self.tree["columns"], self._english_headings):
            self.tree.heading(col, text=self.t(heading))
        self.status["values"] = [self.t(x) for x in QUALITY_NAMES]
        self.status_var.set(self.t(status))
        self.stability["values"] = [self.t(x) for x in STABILITY_OPTIONS]
        stability = next((key for key, days in STABILITY_OPTIONS.items() if days == duration), "Any duration")
        self.stability_var.set(self.t(stability))
        self.proto["values"] = [self.t("All protocols"), "HTTP", "HTTPS", "SOCKS4", "SOCKS5"]
        self.proto_var.set(self.t("All protocols") if protocol == "all protocols" else protocol.upper())
        self.update_countries(preferred=country_code)
        self.refresh_view()

    def build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("App.TFrame", background=self.BG)
        style.configure("Panel.TFrame", background=self.PANEL)
        style.configure("Title.TLabel", background=self.PANEL, foreground=self.FG,
                        font=("Segoe UI", 23, "bold"))
        style.configure("Muted.TLabel", background=self.BG, foreground=self.MUTED,
                        font=("Segoe UI", 10))
        style.configure("Panel.TLabel", background=self.PANEL, foreground=self.FG,
                        font=("Segoe UI", 10))
        style.configure("App.TButton", background="#382217", foreground=self.FG,
                        borderwidth=1, bordercolor=self.BORDER, focusthickness=0,
                        font=("Segoe UI", 10, "bold"), padding=(12, 9))
        style.map("App.TButton", background=[("disabled", "#30231d"), ("pressed", "#7a3b16"),
                                               ("active", "#633316")],
                  foreground=[("disabled", "#947d70"), ("active", "#ffffff")])
        style.configure("Accent.TButton", background=self.ACCENT, foreground="#180b05",
                        borderwidth=1, bordercolor="#ffbb59", focusthickness=0,
                        font=("Segoe UI", 10, "bold"), padding=(15, 10))
        style.map("Accent.TButton", background=[("disabled", "#65442d"),
                                                  ("pressed", "#e66307"), ("active", "#ffb33e")],
                  foreground=[("disabled", "#c6afa1"), ("active", "#180b05")])
        style.configure("Quick.TButton", background="#2a1a13", foreground="#ffe2c8",
                        borderwidth=1, bordercolor="#482b1b", font=("Segoe UI", 9),
                        padding=(10, 6))
        style.map("Quick.TButton", background=[("active", "#5a2d14"), ("pressed", "#783a0f")],
                  foreground=[("active", "#ffffff")])
        style.configure("TCombobox", fieldbackground=self.FIELD, background="#382217",
                        foreground=self.FG, arrowcolor=self.ACCENT,
                        bordercolor=self.BORDER, lightcolor=self.BORDER, darkcolor=self.BORDER,
                        selectbackground=self.FIELD, selectforeground=self.FG, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", self.FIELD)],
                  foreground=[("readonly", self.FG)], background=[("active", "#57301a")])
        style.configure("TEntry", fieldbackground=self.FIELD, foreground=self.FG,
                        insertcolor=self.ACCENT, bordercolor=self.BORDER, padding=7)
        style.configure("TSpinbox", fieldbackground=self.FIELD, foreground=self.FG,
                        arrowcolor=self.ACCENT, background="#382217", bordercolor=self.BORDER)
        style.configure("TCheckbutton", background=self.BG, foreground=self.FG,
                        font=("Segoe UI", 10), indicatorcolor=self.FIELD)
        style.map("TCheckbutton", background=[("active", self.BG)],
                  foreground=[("active", "#ffb75e")], indicatorcolor=[("selected", self.ACCENT)])
        style.configure("TNotebook", background=self.BG, borderwidth=0)
        style.configure("TNotebook.Tab", background="#322015", foreground=self.MUTED,
                        padding=(15, 9), font=("Segoe UI", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#71370f"), ("active", "#4b2c19")],
                  foreground=[("selected", "#ffffff"), ("active", "#ffffff")])
        style.configure("App.Treeview", background="#1c110d", foreground=self.FG,
                        fieldbackground="#1c110d", rowheight=32,
                        font=("Segoe UI", 10), borderwidth=0, bordercolor=self.BORDER,
                        lightcolor=self.BORDER, darkcolor=self.BORDER)
        style.map("App.Treeview", background=[("selected", "#98501a")],
                  foreground=[("selected", "#ffffff")])
        style.configure("App.Treeview.Heading", background="#392114", foreground="#ffe4c8",
                        font=("Segoe UI", 10, "bold"), padding=9, borderwidth=0)
        style.map("App.Treeview.Heading", background=[("active", "#693817")])
        style.configure("Vertical.TScrollbar", background="#51301d", troughcolor=self.FIELD,
                        bordercolor=self.FIELD, arrowcolor="#ff9c30")
        style.configure("Horizontal.TScrollbar", background="#51301d", troughcolor=self.FIELD,
                        bordercolor=self.FIELD, arrowcolor="#ff9c30")
        self.root.option_add("*TCombobox*Listbox.background", self.FIELD)
        self.root.option_add("*TCombobox*Listbox.foreground", self.FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", "#98501a")
        outer = ttk.Frame(self.root, style="App.TFrame", padding=18)
        outer.pack(fill="both", expand=True)

        # Native Tk widgets throughout: the branding image is the user's own icon.
        head_border = tk.Frame(outer, bg=self.BORDER, padx=1, pady=1)
        head_border.pack(fill="x", pady=(0, 15))
        head = tk.Frame(head_border, bg=self.PANEL, padx=16, pady=11)
        head.pack(fill="x")
        try:
            self.header_logo = tk.PhotoImage(file=str(TRAY_IMAGE)).subsample(4)
            tk.Label(head, image=self.header_logo, bg=self.PANEL, bd=0).pack(side="left", padx=(0, 14))
        except tk.TclError:
            self.header_logo = None
        title_area = tk.Frame(head, bg=self.PANEL)
        title_area.pack(side="left", fill="y", pady=5)
        ttk.Label(title_area, text="PROXY ATLAS", style="Title.TLabel").pack(anchor="w")
        tk.Label(title_area, text="COLLECT / VERIFY / STABILITY", bg=self.PANEL,
                 fg="#ffaa4c", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(3, 0))
        ttk.Button(head, text="⚙  Settings", style="App.TButton",
                   command=self.open_settings).pack(side="right", padx=(9, 0), pady=14)
        ttk.Button(head, text="⬇  Updates", style="App.TButton",
                   command=self.open_updates).pack(side="right", padx=(9, 0), pady=14)
        self._desktop_badge = tk.Label(head, text=(f"●  ПРОГРАММА  ·  v{APP_VERSION}" if self.settings["language"] == "ru" else
                             f"●  DESKTOP  ·  v{APP_VERSION}"), bg=self.PANEL, fg="#fdb56d",
                 font=("Segoe UI", 9, "bold"))
        self._desktop_badge.pack(side="right", padx=(12, 10))
        controls = ttk.Frame(outer, style="Panel.TFrame", padding=12)
        controls.pack(fill="x", pady=(0, 10))
        ttk.Label(controls, text="Search", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        self.search_entry = ttk.Entry(controls, textvariable=self.search_var,
                                      style="App.TEntry", width=32)
        self.search_entry.grid(row=1, column=0, sticky="ew", padx=(0, 10), pady=(5, 0))
        ttk.Label(controls, text="Country", style="Panel.TLabel").grid(row=0, column=1, sticky="w")
        self.country = ttk.Combobox(controls, textvariable=self.country_var, state="readonly",
                                    values=["All countries"], width=26)
        self.country.grid(row=1, column=1, padx=(0, 10), pady=(5, 0), sticky="ew")
        # Never post Tk's native combobox list: it has no space for a pinned
        # search field, and its focus handoff can overwrite typed text.
        self.country.bind("<Button-1>", self._toggle_country_popup)
        self.country.bind("<Down>", self._open_country_popup_key)
        self.country.bind("<Return>", self._open_country_popup_key)
        self.country.bind("<space>", self._open_country_popup_key)
        self.country.bind("<Escape>", lambda _event: self._close_country_popup() or "break")
        self.root.bind("<ButtonPress-1>", self._country_outside_click, add="+")
        ttk.Label(controls, text="Protocol", style="Panel.TLabel").grid(row=0, column=2, sticky="w")
        self.proto = ttk.Combobox(controls, textvariable=self.proto_var, state="readonly", width=15,
                                  values=["All protocols", "HTTP", "HTTPS", "SOCKS4", "SOCKS5"])
        self.proto.grid(row=1, column=2, padx=(0, 10), pady=(5, 0), sticky="ew")
        ttk.Label(controls, text="Verification", style="Panel.TLabel").grid(row=0, column=3, sticky="w")
        self.status = ttk.Combobox(controls, textvariable=self.status_var, state="readonly", width=16,
                                   values=["All statuses", "Excellent", "Good", "Slow", "Stale", "Offline", "Not checked"])
        self.status.grid(row=1, column=3, pady=(5, 0), sticky="ew")
        ttk.Label(controls, text="Stability", style="Panel.TLabel").grid(row=0, column=4, sticky="w", padx=(10, 0))
        self.stability = ttk.Combobox(controls, textvariable=self.stability_var,
                                      state="readonly", width=13, values=list(STABILITY_OPTIONS))
        self.stability.grid(row=1, column=4, sticky="ew", padx=(10, 0), pady=(5, 0))
        controls.grid_columnconfigure(0, weight=3)
        controls.grid_columnconfigure(1, weight=2)
        controls.grid_columnconfigure(2, weight=1)
        controls.grid_columnconfigure(3, weight=1)
        controls.grid_columnconfigure(4, weight=1)
        for var in (self.search_var, self.country_var, self.proto_var, self.status_var, self.stability_var):
            var.trace_add("write", lambda *_: self.schedule_render())
        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill="x", pady=(0, 10))
        self.refresh_button = ttk.Button(actions, text="↻  Collect + verify", style="Accent.TButton",
                                         command=self.start_refresh)
        self.refresh_button.pack(side="left", padx=(0, 7))
        self.check_button = ttk.Button(actions, text="✓  Check more / selected", style="App.TButton",
                                       command=self.start_check)
        self.check_button.pack(side="left", padx=(0, 7))
        self.stop_button = ttk.Button(actions, text="Stop", style="App.TButton", command=self.stop_check,
                                      state="disabled")
        self.stop_button.pack(side="left", padx=(0, 7))
        ttk.Label(actions, text="Checks per stage:", style="Muted.TLabel").pack(side="left", padx=(10, 4))
        ttk.Label(actions, textvariable=self.count_var, style="Muted.TLabel").pack(
            side="left", padx=(0, 12))
        ttk.Button(actions, text="Export TXT", style="App.TButton",
                   command=lambda: self.export("txt")).pack(side="right", padx=(6, 0))
        ttk.Button(actions, text="Export CSV", style="App.TButton",
                   command=lambda: self.export("csv")).pack(side="right", padx=(6, 0))
        # Keep this strip for actual filters only. Copy/favorite actions already
        # live on each table row, with multi-select shortcuts and a context menu.
        quick = ttk.Frame(outer, style="App.TFrame")
        quick.pack(fill="x", pady=(0, 6))
        ttk.Button(quick, text="✕  Clear search", style="Quick.TButton",
                   command=lambda: self.search_var.set("")).pack(side="right", padx=(6, 0))
        ttk.Checkbutton(quick, text="Current only", variable=self.only_current,
                        command=self.schedule_render).pack(side="right", padx=(6, 0))
        ttk.Checkbutton(quick, text="★  Favorites", variable=self.only_favorites,
                        command=self.schedule_render).pack(side="right", padx=(6, 0))
        ttk.Checkbutton(quick, text="Hide outdated (keep ★)",
                        variable=self.hide_outdated_except_favorites,
                        command=self.on_hide_outdated_changed).pack(side="left", padx=(0, 6))
        quality_bar = ttk.Frame(outer, style="App.TFrame")
        quality_bar.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(quality_bar, text="✓  Verified good only", variable=self.only_good,
                        command=lambda: self.on_filter_changed("good")).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(quality_bar, text="⚡ Excellent only (≤ 800 ms)", variable=self.only_excellent,
                        command=lambda: self.on_filter_changed("excellent")).pack(side="left", padx=(0, 12))
        ttk.Label(quality_bar, text="Good: max latency, ms:", style="Muted.TLabel").pack(side="left")
        self.threshold = ttk.Combobox(quality_bar, textvariable=self.good_ms, state="readonly", width=7,
                                      values=self.threshold_values())
        self.threshold.pack(side="left", padx=(6, 8))
        self.threshold.bind("<<ComboboxSelected>>", self.on_threshold_changed)
        ttk.Checkbutton(quality_bar, textvariable=self.auto_label, variable=self.auto_on,
                        command=self.on_auto_changed).pack(side="right")
        ttk.Label(quality_bar, text="Unverified proxies are shown before checking", style="Muted.TLabel").pack(side="right", padx=(8, 18))
        columns = ("favorite", "address", "copy", "protocol", "country", "city", "latency", "status", "stability", "checked", "fresh", "source")
        ttk.Label(outer, text="Stability is based on successful checks; no history means too few observations.",
                  style="Muted.TLabel", wraplength=1160).pack(anchor="w", pady=(0, 6))
        table = ttk.Frame(outer, style="App.TFrame")
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended",
                                 style="App.Treeview")
        self.tree.tag_configure("odd", background="#241711")
        self.tree.tag_configure("even", background="#1c110d")
        self.tree.tag_configure("star", foreground="#ffd28c")
        headings = ("★", "Proxy IP:PORT", "⧉", "Type", "Country", "City",
                    "Latency, ms", "Quality", "Stability", "Checked", "Availability", "Sources")
        self._english_headings = headings
        widths = (40, 175, 42, 80, 190, 120, 105, 115, 135, 120, 94, 180)
        for col, heading, width in zip(columns, headings, widths):
            if col in ("favorite", "copy"):
                self.tree.heading(col, text=heading)
            else:
                self.tree.heading(col, text=heading, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=width, minwidth=width if col in ("favorite", "copy") else 65,
                             stretch=(col in ("address", "city", "source")),
                             anchor="center" if col in ("favorite", "copy", "latency", "fresh") else "w")
        table.grid_rowconfigure(0, weight=1)
        table.grid_columnconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        bar.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=bar.set, xscrollcommand=horizontal.set)
        self.tree.bind("<Button-1>", self.on_table_click)
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.show_context_menu)
        self.tree.bind("<Control-c>", self.copy_selected)
        self.tree.bind("<Control-Shift-C>", lambda event: self.copy_selected(event, with_scheme=True))
        self.tree.bind("<Control-a>", self.select_all_visible)
        self.tree.bind("<KeyPress-f>", self.favorite_shortcut)
        self.tree.bind("<KeyPress-F>", self.favorite_shortcut)
        self.menu = tk.Menu(self.root, tearoff=0, background=self.PANEL, foreground=self.FG,
                            activebackground="#98501a", activeforeground=self.FG)
        footer = ttk.Frame(outer, style="App.TFrame")
        footer.pack(fill="x", pady=(10, 0))
        self.stats = ttk.Label(footer, text="Loading cache…", style="Muted.TLabel")
        self.stats.pack(side="left")
        self.message = ttk.Label(footer, text="Click the address or copy icon to copy IP:PORT", style="Muted.TLabel")
        self.message.pack(side="right")
        self.sort_col, self.sort_reverse = "latency", False

    def threshold_values(self):
        return [str(x) for x in sorted({1000, 1500, 2500, 4000, self.settings["good_ms"]})]

    def update_auto_label(self):
        self.auto_label.set((f"↻ Авто каждые {self.settings['refresh_minutes']} мин"
                             if self.settings["language"] == "ru" else
                             f"↻ Auto every {self.settings['refresh_minutes']} min"))

    def on_threshold_changed(self, event=None):
        self.settings["good_ms"] = int(self.good_ms.get())
        self.persist_settings()
        self.schedule_render()

    def on_auto_changed(self):
        self.settings["auto_refresh"] = self.auto_on.get()
        self.persist_settings()

    def on_filter_changed(self, source=None):
        # Explicitly chosen quality modes are exclusive. Unticking "Excellent"
        # returns to ALL, including unverified and failed addresses.
        if source == "excellent":
            self.only_good.set(False)
        elif source == "good" and self.only_good.get():
            self.only_excellent.set(False)
        self.settings["filter_good"] = self.only_good.get()
        self.settings["filter_excellent"] = self.only_excellent.get()
        self.persist_settings()
        self.schedule_render()

    def persist_settings(self):
        try:
            save_settings_file(self.settings, SETTINGS_PATH)
        except OSError as exc:
            self.set_message(f"{self.t('Could not save settings:')} {exc}")

    def on_hide_outdated_changed(self):
        self.settings["hide_outdated_except_favorites"] = self.hide_outdated_except_favorites.get()
        self.persist_settings()
        self.schedule_render()

    def quality(self, row):
        return quality_of(row, int(self.good_ms.get()),
                          max_age_seconds=self.settings["freshness_minutes"] * 60)

    def is_fresh(self, row):
        return freshness(row, max_age_seconds=self.settings["freshness_minutes"] * 60)

    def open_settings(self):
        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.lift()
            self.settings_window.focus_force()
            return
        window = tk.Toplevel(self.root)
        self.settings_window = window
        window.title("Proxy Atlas · Settings")
        window.geometry("850x640")
        window.minsize(700, 540)
        window.configure(bg=self.BG)
        window.transient(self.root)
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        frame = ttk.Frame(window, style="App.TFrame", padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="⚙  Proxy Atlas Settings", style="Title.TLabel").pack(
            anchor="w", pady=(0, 12))
        notebook = ttk.Notebook(frame)
        notebook.pack(fill="both", expand=True)
        fields = {}
        switches = {}

        def tab(title):
            panel = ttk.Frame(notebook, style="Panel.TFrame", padding=16)
            notebook.add(panel, text=title)
            panel.grid_columnconfigure(1, weight=1)
            return panel

        def number(panel, row, key, label, description):
            ttk.Label(panel, text=label, style="Panel.TLabel").grid(
                row=row * 2, column=0, sticky="w", padx=(0, 16), pady=(10, 2))
            var = tk.StringVar(value=str(self.settings[key]))
            low, high = SETTING_RANGES[key]
            entry = ttk.Spinbox(panel, from_=low, to=high, textvariable=var, width=12)
            entry.grid(row=row * 2, column=1, sticky="w", pady=(10, 2))
            ttk.Label(panel, text=description, style="PanelHint.TLabel", wraplength=510).grid(
                row=row * 2 + 1, column=0, columnspan=2, sticky="w", pady=(0, 4))
            fields[key] = var

        def toggle(panel, row, key, label, description):
            var = tk.BooleanVar(value=self.settings[key])
            ttk.Checkbutton(panel, text=label, variable=var, style="Panel.TCheckbutton").grid(
                row=row * 2, column=0, columnspan=2, sticky="w", pady=(12, 2))
            ttk.Label(panel, text=description, style="PanelHint.TLabel", wraplength=510).grid(
                row=row * 2 + 1, column=0, columnspan=2, sticky="w")
            switches[key] = var

        style = ttk.Style()
        style.configure("PanelHint.TLabel", background=self.PANEL, foreground=self.MUTED,
                        font=("Segoe UI", 9))
        style.configure("Panel.TCheckbutton", background=self.PANEL,
                        foreground=self.FG, font=("Segoe UI", 10), indicatorcolor=self.FIELD)
        style.map("Panel.TCheckbutton", background=[("active", self.PANEL)],
                  foreground=[("active", self.FG)], indicatorcolor=[("selected", self.ACCENT)])
        collection = tab("Collection and refresh")
        number(collection, 0, "max_proxies", "Proxies in database", "0 = unlimited; favorites are retained.")
        number(collection, 1, "checks_per_batch", "Checks per batch", "1 to 5000; independent of database size.")
        number(collection, 2, "refresh_minutes", "Refresh interval (min)", "5 to 1440 minutes while the app is running.")
        number(collection, 3, "source_timeout", "Source timeout (sec)", "For each public proxy list download.")
        toggle(collection, 4, "auto_refresh", "Automatically refresh lists", "The first collection still runs for an empty cache.")

        checks = tab("Verification")
        number(checks, 0, "test_timeout", "Proxy timeout (sec)", "Overall timeout per connection and request.")
        number(checks, 1, "parallel_checks", "Parallel checks", "1 to 32. Higher settings increase network load.")
        number(checks, 2, "good_ms", "Good up to (ms)", "Uses the slower of two successful checks.")
        number(checks, 3, "freshness_minutes", "Check freshness (min)", "Checks older than this are stale.")
        toggle(checks, 4, "auto_check", "Verify after collection", "Manual verification remains available.")
        toggle(checks, 5, "check_selected_country", "Verify selected country only", "All countries does not restrict by country.")
        toggle(checks, 6, "auto_check_all", "Verify all collected automatically",
               "Continue in batches until every eligible proxy is checked. Stop cancels the queue.")

        sources_tab = tab("Source catalog")
        ttk.Label(sources_tab, text="Add public TXT/JSON list URLs. Country search works for any selected country.",
                  style="PanelHint.TLabel", wraplength=540).grid(
                      row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        source_tree = ttk.Treeview(sources_tab, columns=("name", "url", "kind", "protocol"),
                                   show="headings", height=8, selectmode="browse")
        for col, title, width in (("name", "Name", 130), ("url", "URL", 250),
                                  ("kind", "Format", 58), ("protocol", "Protocol", 73)):
            source_tree.heading(col, text=self.t(title))
            source_tree.column(col, width=width, minwidth=45,
                               stretch=col == "url")
        source_tree.grid(row=1, column=0, columnspan=2, sticky="nsew")
        source_scroll = ttk.Scrollbar(sources_tab, orient="vertical", command=source_tree.yview)
        source_scroll.grid(row=1, column=2, sticky="ns")
        source_tree.configure(yscrollcommand=source_scroll.set)
        sources_tab.grid_rowconfigure(1, weight=1)
        name_var, url_var = tk.StringVar(), tk.StringVar()
        format_var, protocol_var = tk.StringVar(value="txt"), tk.StringVar(value="http")
        inputs = ttk.Frame(sources_tab, style="Panel.TFrame")
        inputs.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 6))
        inputs.grid_columnconfigure(1, weight=1)
        ttk.Label(inputs, text="Name", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Entry(inputs, textvariable=name_var, width=18).grid(row=1, column=0, padx=(0, 5), sticky="ew")
        ttk.Label(inputs, text="URL", style="Panel.TLabel").grid(row=0, column=1, sticky="w")
        ttk.Entry(inputs, textvariable=url_var, width=36).grid(row=1, column=1, padx=(0, 5), sticky="ew")
        ttk.Label(inputs, text="Format", style="Panel.TLabel").grid(row=0, column=2, sticky="w")
        ttk.Combobox(inputs, textvariable=format_var, values=("txt", "json"),
                     state="readonly", width=5).grid(row=1, column=2, padx=(0, 5))
        ttk.Label(inputs, text="Protocol", style="Panel.TLabel").grid(row=0, column=3, sticky="w")
        ttk.Combobox(inputs, textvariable=protocol_var,
                     values=("auto", "http", "https", "socks4", "socks5"),
                     state="readonly", width=7).grid(row=1, column=3)

        def reload_sources():
            for iid in source_tree.get_children():
                source_tree.delete(iid)
            for index, row in enumerate(load_sources()):
                source_tree.insert("", "end", iid=str(index), values=row)

        def add_source():
            try:
                row = validate_source((name_var.get(), url_var.get(), format_var.get(), protocol_var.get()))
                current = load_sources()
                save_sources(current + [row])
            except (ValueError, OSError) as exc:
                messagebox.showerror(APP_NAME, self.t(str(exc)), parent=window)
                return
            reload_sources()
            name_var.set("")
            url_var.set("")
            self.set_message("Source saved. Refresh to collect from it.")

        def remove_source():
            selection = source_tree.selection()
            if not selection:
                messagebox.showinfo(APP_NAME, self.t("Select a source to remove."), parent=window)
                return
            current = load_sources()
            index = int(selection[0])
            if not messagebox.askyesno(APP_NAME, self.t("Remove this source?") + "\n" + current[index][0], parent=window):
                return
            try:
                save_sources(current[:index] + current[index + 1:])
            except (ValueError, OSError) as exc:
                messagebox.showerror(APP_NAME, self.t(str(exc)), parent=window)
                return
            reload_sources()
            self.set_message("Source removed. Existing proxy history is retained.")

        source_actions = ttk.Frame(sources_tab, style="Panel.TFrame")
        source_actions.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(7, 3))
        ttk.Button(source_actions, text=self.t("Add source"), command=add_source,
                   style="Accent.TButton").pack(side="left")
        ttk.Button(source_actions, text=self.t("Remove selected"),
                   command=remove_source).pack(side="left", padx=(8, 0))
        ttk.Label(sources_tab, text="Up to 60 HTTPS direct TXT/JSON feeds; ordinary HTML websites cannot be parsed.",
                  style="PanelHint.TLabel", wraplength=540).grid(
                      row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        reload_sources()

        display = tab("Display")
        language_var = tk.StringVar(value="Русский" if self.settings["language"] == "ru" else "English")
        toggle(display, 0, "filter_good", "Show only good and excellent", "Hides unverified, slow and offline proxies.")
        toggle(display, 1, "filter_excellent", "Show only excellent", "Two successful checks with up to 800 ms latency.")
        toggle(display, 2, "close_to_tray", "Close button sends app to tray", "Collection and checking continue in background.")
        toggle(display, 3, "minimize_to_tray", "Minimize button sends app to tray", "Use the tray icon to reopen the app or quit.")
        toggle(display, 4, "hide_outdated_except_favorites", "Hide outdated except favorites",
               "Hides old checks and archived proxies; starred ones stay visible. Unverified new proxies remain visible.")
        ttk.Label(display, text="Stability filter is in the main window. "
                  "Duration is based on successful checks, not source age.",
                  style="PanelHint.TLabel", wraplength=500).grid(
                      row=10, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(display, text="Language", style="Panel.TLabel").grid(
            row=11, column=0, sticky="w", pady=(12, 2))
        language_box = ttk.Combobox(display, textvariable=language_var,
                                    values=["English", "Русский"], state="readonly", width=15)
        language_box.grid(row=11, column=1, sticky="w", pady=(12, 2))
        ttk.Label(display, text="Choose the interface language. The change takes effect immediately.",
                  style="PanelHint.TLabel", wraplength=500).grid(
                      row=12, column=0, columnspan=2, sticky="w")

        buttons = ttk.Frame(frame, style="App.TFrame")
        buttons.pack(fill="x", pady=(14, 0))
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="right", padx=(8, 0))

        def save():
            data = {key: var.get() for key, var in switches.items()}
            data["language"] = "ru" if language_var.get() == "Русский" else "en"
            for key, var in fields.items():
                try:
                    data[key] = int(var.get().strip())
                except ValueError:
                    messagebox.showerror(APP_NAME, (f"Введите целое число: {key}" if self.settings["language"] == "ru" else f"Enter an integer: {key}"), parent=window)
                    return
            try:
                data = validate_settings(data)
            except ValueError as exc:
                messagebox.showerror(APP_NAME, (f"Проверьте настройки: {exc}" if self.settings["language"] == "ru" else f"Check settings: {exc}"), parent=window)
                return
            if data["filter_excellent"]:
                data["filter_good"] = False
            try:
                save_settings_file(data, SETTINGS_PATH)
            except OSError as exc:
                messagebox.showerror(APP_NAME, (f"Не удалось сохранить: {exc}" if self.settings["language"] == "ru" else f"Could not save: {exc}"), parent=window)
                return
            self.settings = data
            self.count_var.set(str(data["checks_per_batch"]))
            self.good_ms.set(str(data["good_ms"]))
            self.threshold["values"] = self.threshold_values()
            self.auto_on.set(data["auto_refresh"])
            self.only_good.set(data["filter_good"])
            self.only_excellent.set(data["filter_excellent"])
            self.hide_outdated_except_favorites.set(data["hide_outdated_except_favorites"])
            self.retranslate_ui()
            self.schedule_render()
            self.set_message("Settings saved; new checks use the updated values")
            window.destroy()

        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(side="right")
        window.bind("<Escape>", lambda event: window.destroy())
        window.bind("<Control-Return>", lambda event: save())
        for tab_id in notebook.tabs():
            label = notebook.tab(tab_id, "text")
            notebook.tab(tab_id, text=self.t(label))
        self._translate_widgets(window)
        window.title(self.t("Proxy Atlas · Settings"))
        window.focus_set()

    def open_updates(self):
        """Queue trusted, versioned ZIPs. No fabricated server or silent downloads."""
        if self.updates_window is not None and self.updates_window.winfo_exists():
            self.updates_window.lift()
            return
        window = tk.Toplevel(self.root)
        self.updates_window = window
        window.title("Proxy Atlas · Updates")
        window.geometry("660x440")
        window.minsize(550, 400)
        window.configure(bg=self.BG)
        window.transient(self.root)
        frame = ttk.Frame(window, style="App.TFrame", padding=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=(f"⬇  Обновления · версия {local_updater.installed_version(INSTALL_DIR)}" if self.settings["language"] == "ru"
                              else f"⬇  Updates · version {local_updater.installed_version(INSTALL_DIR)}"),
                  style="Title.TLabel").pack(anchor="w", pady=(0, 12))
        ttk.Label(frame, text="Place an update ZIP in UPDATE or select it here. "
                  "The package is installed on restart after version and SHA-256 checks.",
                  style="Muted.TLabel", wraplength=590, justify="left").pack(anchor="w", pady=(0, 16))

        def choose_zip():
            filename = filedialog.askopenfilename(parent=window, title="Select an update package",
                                                  filetypes=[("Update ZIP package", "*.zip")])
            if filename:
                try:
                    destination = local_updater.stage_package(filename, INSTALL_DIR)
                except (local_updater.UpdateError, OSError) as exc:
                    messagebox.showerror(APP_NAME, self.t(str(exc)), parent=window)
                    return
                self.update_queued(destination.name)

        ttk.Button(frame, text="📁  Select update ZIP", style="App.TButton",
                   command=choose_zip).pack(anchor="w", pady=(0, 16))
        ttk.Label(frame, text="Download from a direct HTTPS URL", style="Muted.TLabel").pack(anchor="w")
        url = tk.StringVar()
        sha = tk.StringVar()
        ttk.Entry(frame, textvariable=url, width=80).pack(fill="x", pady=(6, 8))
        ttk.Label(frame, text="ZIP SHA-256 (64 characters from a trusted source)",
                  style="Muted.TLabel").pack(anchor="w")
        ttk.Entry(frame, textvariable=sha, width=80).pack(fill="x", pady=(6, 10))
        self.update_status = tk.StringVar(value="No update server is configured: provide a URL and SHA-256.")
        ttk.Label(frame, textvariable=self.update_status, style="Muted.TLabel",
                  wraplength=580).pack(anchor="w", pady=(0, 10))

        def download():
            self.download_button.configure(state="disabled")
            self.update_status.set(self.t("Downloading and verifying ZIP…"))
            address, checksum = url.get().strip(), sha.get().strip()

            def worker():
                try:
                    name = local_updater.download_package(address, checksum, INSTALL_DIR)
                    self.events.put(("update_download_done", name.name))
                except Exception as exc:
                    self.events.put(("update_download_error", str(exc)))
            threading.Thread(target=worker, daemon=True).start()

        self.download_button = ttk.Button(frame, text="⬇  Download update", style="App.TButton",
                                          command=download)
        self.download_button.pack(anchor="w")
        self._translate_widgets(window)
        window.title(self.t("Proxy Atlas · Updates"))
        self.update_status.set(self.t("No update server is configured: provide a URL and SHA-256."))
        window.bind("<Escape>", lambda *_: window.destroy())

    def update_queued(self, package_name):
        if messagebox.askyesno(APP_NAME, f"{package_name} готов к установке. Перезапустить Proxy Atlas?" if self.settings["language"] == "ru" else f"{package_name} is ready to install. Restart Proxy Atlas now?",
                               parent=self.updates_window if self.updates_window and self.updates_window.winfo_exists() else self.root):
            self.restart_for_update()
        else:
            self.set_message("Update queued in UPDATE; installed on next launch")
            if self.updates_window and self.updates_window.winfo_exists():
                self.update_status.set(self.t("Package queued in UPDATE; installed on next launch."))

    def restart_for_update(self):
        """Launcher waits until old process exits, then installs package and opens app."""
        try:
            kwargs = {"cwd": str(INSTALL_DIR)}
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([sys.executable, str(INSTALL_DIR / "launcher.pyw"),
                              "--wait-pid", str(os.getpid())], **kwargs)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Could not restart: {exc}")
            return
        self.exit_app()

    def hide_to_tray(self):
        if self._closing:
            return False
        if not self._tray.show():
            messagebox.showwarning(APP_NAME, "Tray unavailable. Run Launch_Proxy_Atlas.bat "
                                   "to install Pillow and pystray. The window will stay open.",
                                   parent=self.root)
            return False
        self.root.withdraw()
        return True

    def show_from_tray(self):
        self._tray.stop()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_unmap(self, event):
        if (event.widget is self.root and self.settings["minimize_to_tray"]
                and not self._closing):
            if self.minimize_after is not None:
                self.root.after_cancel(self.minimize_after)
            self.minimize_after = self.root.after(150, self._handle_minimize)

    def _handle_minimize(self):
        self.minimize_after = None
        if not self._closing and self.root.state() == "iconic":
            if not self.hide_to_tray():
                self.root.deiconify()

    def save_cache_before_exit(self):
        """Commit the newest snapshot before updater starts; older writers skip it."""
        snapshot = {"updated": self.last_refresh, "records": [dict(r) for r in self.records.values()]}
        with self.cache_lock:
            self.cache_generation += 1
            try:
                ROOT.mkdir(parents=True, exist_ok=True)
                tmp = CACHE_PATH.with_name(f"cache.exit.{os.getpid()}.tmp")
                try:
                    tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, CACHE_PATH)
                finally:
                    tmp.unlink(missing_ok=True)
            except OSError as exc:
                self.set_message(f"{self.t('Could not save database:')} {exc}")

    def load_cache(self):
        try:
            if CACHE_PATH.exists():
                data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(data.get("records"), list):
                    for r in data["records"]:
                        if isinstance(r, dict) and make_record(r.get("protocol"), r.get("ip"), r.get("port")):
                            clean = make_record(r["protocol"], r["ip"], r["port"], r.get("country"),
                                                r.get("city"), r.get("latency"))
                            clean["sources"] = list(dict.fromkeys(str(x)[:60] for x in r.get("sources", [])
                                                                   if isinstance(x, str)))
                            legacy_statuses = {"\u0420\u0430\u0431\u043e\u0442\u0430\u0435\u0442": "Online",
                                               "\u041d\u0435 \u0440\u0430\u0431\u043e\u0442\u0430\u0435\u0442": "Offline",
                                               "\u041d\u0435 \u043f\u0440\u043e\u0432\u0435\u0440\u0435\u043d": "Not checked"}
                            status = legacy_statuses.get(r.get("status"), r.get("status"))
                            clean["status"] = status if status in ("Online", "Offline", "Not checked") else "Not checked"
                            clean["checked"] = str(r.get("checked", ""))
                            clean["ssl"] = r.get("ssl") is True
                            clean["archived"] = r.get("archived") is True
                            clean["confirmed"] = 2 if r.get("confirmed") == 2 else 0
                            previous_streak = validated_streak(r)
                            if previous_streak:
                                clean.update(previous_streak)
                            self.records[clean["key"]] = clean
                    self.last_refresh = str(data.get("updated", ""))
        except (ValueError, OSError, TypeError, AttributeError) as e:
            self.set_message(f"{self.t('Could not load cache:')} {e}")

    def load_history(self):
        try:
            self.history = load_history_file(self.history_path)
            for key, row in self.records.items():
                if key in self.history:
                    row.update(self.history[key])
                else:
                    previous = validated_streak(row)
                    if previous:
                        self.history[key] = previous
        except (ValueError, OSError, TypeError) as exc:
            self.set_message(f"{self.t('Could not load stability history:')} {exc}")

    def save_history(self):
        try:
            save_history_file(self.history, self.history_path)
        except OSError as exc:
            self.set_message(f"{self.t('Could not save stability history:')} {exc}")

    def load_favorites(self):
        try:
            favorites = load_favorites_file(FAVORITES_PATH)
            for key, row in favorites.items():
                if key in self.records:
                    self.records[key]["favorite"] = True
                else:
                    if key in self.history:
                        row.update(self.history[key])
                    self.records[key] = row
        except (ValueError, OSError, TypeError, AttributeError) as e:
            self.set_message(f"{self.t('Could not load favorites:')} {e}")

    def save_favorites(self):
        try:
            write_favorites_file((r for r in self.records.values() if r.get("favorite")),
                                 FAVORITES_PATH)
        except OSError as e:
            self.set_message(f"{self.t('Could not save favorites:')} {e}")

    def save_cache(self):
        # Serialize generation swaps: old save threads cannot overwrite recent results.
        snapshot = {"updated": self.last_refresh, "records": [dict(r) for r in self.records.values()]}
        with self.cache_lock:
            self.cache_generation += 1
            generation = self.cache_generation
        def write():
            tmp = CACHE_PATH.with_name(f"cache.{threading.get_ident()}.tmp")
            try:
                ROOT.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
                with self.cache_lock:
                    if generation == self.cache_generation:
                        os.replace(tmp, CACHE_PATH)
            except OSError as e:
                self.events.put(("info", f"Could not save cache: {e}"))
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        threading.Thread(target=write, daemon=True).start()

    def set_message(self, text):
        self.message.configure(text=self.t(text)[:125])

    def _country_matches(self, text):
        """Match localized names, English names, and ISO codes; never select yet."""
        needle = text.strip().casefold()
        if not needle:
            return list(self._country_choices)
        matches = []
        for index, label in enumerate(self._country_choices):
            match = re.search(r"\(([A-Z]{2})\)$", label)
            code = match.group(1) if match else ""
            if code:
                aliases = (label, country_name(code, "ru"), country_name(code, "en"), code)
            elif index == 0:
                aliases = (label, "Все страны", "All countries")
            else:
                aliases = (label, "Неизвестно", "Unknown")
            folded = [alias.casefold() for alias in aliases]
            if needle in folded:
                rank = 0
            elif any(alias.startswith(needle) for alias in folded):
                rank = 1
            elif any(needle in alias for alias in folded):
                rank = 2
            else:
                continue
            matches.append((rank, index, label))
        return [label for _rank, _index, label in sorted(matches)]

    def _toggle_country_popup(self, event=None):
        if self._country_popup is not None and self._country_popup.winfo_exists():
            self._close_country_popup()
        else:
            self._open_country_popup()
        return "break"  # Suppress the native ttk popdown on Windows.

    def _open_country_popup_key(self, event=None):
        self._open_country_popup()
        return "break"

    def _open_country_popup(self):
        if self._closing:
            return
        if self._country_popup is not None and self._country_popup.winfo_exists():
            self._country_search.focus_set()
            return
        self.country.update_idletasks()
        popup = tk.Toplevel(self.root)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.configure(bg=self.BORDER)
        self._country_search_var.set("")
        self._country_popup = popup
        width = max(self.country.winfo_width(), 210)
        height = 282
        x = self.country.winfo_rootx()
        y = self.country.winfo_rooty() + self.country.winfo_height()
        if y + height > self.root.winfo_screenheight():
            y = max(0, self.country.winfo_rooty() - height)
        popup.geometry(f"{width}x{height}+{x}+{y}")

        panel = tk.Frame(popup, bg=self.FIELD, padx=1, pady=1)
        panel.pack(fill="both", expand=True)
        search_panel = tk.Frame(panel, bg=self.FIELD)
        search_panel.pack(fill="x", padx=5, pady=(5, 4))
        tk.Label(search_panel, text=("Поиск страны" if self.settings["language"] == "ru"
                                     else "Search country"), bg=self.FIELD, fg="#e6b88d",
                 font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(0, 3))
        self._country_search = tk.Entry(
            search_panel, textvariable=self._country_search_var, bg=self.FIELD,
            fg=self.FG, insertbackground=self.ACCENT, selectbackground="#98501a",
            relief="flat", bd=0, highlightthickness=1, highlightbackground=self.BORDER,
            highlightcolor=self.ACCENT, font=("Segoe UI", 10))
        self._country_search.pack(fill="x", ipady=5)
        self._country_search.configure(exportselection=False)
        self._country_list_frame = tk.Frame(panel, bg=self.FIELD)
        self._country_list_frame.pack(fill="both", expand=True)
        self._country_list = tk.Listbox(
            self._country_list_frame, bg=self.FIELD, fg=self.FG,
            selectbackground="#98501a", selectforeground="#ffffff",
            borderwidth=0, highlightthickness=0, activestyle="none",
            exportselection=False, font=("Segoe UI", 10), takefocus=True)
        scroll = ttk.Scrollbar(self._country_list_frame, orient="vertical",
                               command=self._country_list.yview, style="Vertical.TScrollbar")
        self._country_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self._country_list.pack(side="left", fill="both", expand=True)
        self._country_search.bind("<KeyRelease>", self._country_search_key)
        self._country_search.bind("<Return>", self._choose_first_country)
        self._country_search.bind("<Down>", self._country_focus_list)
        self._country_search.bind("<Escape>", self._country_escape)
        self._country_list.bind("<ButtonRelease-1>", self._country_click_list)
        self._country_list.bind("<Return>", self._country_enter_list)
        self._country_list.bind("<Escape>", self._country_escape)
        self._country_list.bind("<BackSpace>", self._country_back_to_search)
        self._country_list.bind("<KeyPress>", self._country_type_from_list)
        self._country_popup_matches = []
        self._update_country_popup()
        popup.bind("<FocusOut>", self._country_popup_focus_out, add="+")
        popup.deiconify()
        popup.lift()
        # Force focus into the pinned search bar, not the first country row.
        self._country_search.focus_force()

    def _country_search_key(self, event):
        # StringVar updates may also come from paste/context-menu actions.
        if event.keysym not in ("Return", "Escape", "Down", "Up"):
            self._update_country_popup()

    def _update_country_popup(self):
        if self._country_popup is None or not self._country_popup.winfo_exists():
            return
        matches = self._country_matches(self._country_search_var.get())
        self._country_popup_matches = matches
        self._country_list.delete(0, "end")
        for name in matches:
            self._country_list.insert("end", name)
        if matches:
            self._country_list.selection_set(0)
            self._country_list.activate(0)
        # Keep the dropdown compact when a query returns only a few countries;
        # never resize the actual Country selector in the main window.
        height = min(282, max(96, 75 + 22 * len(matches)))
        x = self.country.winfo_rootx()
        y = self.country.winfo_rooty() + self.country.winfo_height()
        if y + height > self.root.winfo_screenheight():
            y = max(0, self.country.winfo_rooty() - height)
        self._country_popup.geometry(f"{max(self.country.winfo_width(), 210)}x{height}+{x}+{y}")
        # List starts with 'All countries' when search is empty; search stays pinned above it.

    def _country_focus_list(self, event=None):
        if self._country_popup_matches:
            self._country_list.focus_set()
            self._country_list.selection_clear(0, "end")
            self._country_list.selection_set(0)
            self._country_list.activate(0)
        return "break"

    def _choose_first_country(self, event=None):
        if self._country_popup_matches:
            self._choose_country(self._country_popup_matches[0])
        return "break"

    def _country_enter_list(self, event=None):
        selected = self._country_list.curselection()
        if selected and selected[0] < len(self._country_popup_matches):
            self._choose_country(self._country_popup_matches[selected[0]])
        return "break"

    def _country_click_list(self, event):
        index = self._country_list.nearest(event.y)
        bounds = self._country_list.bbox(index) if index < len(self._country_popup_matches) else None
        if bounds and bounds[1] <= event.y < bounds[1] + bounds[3]:
            self._choose_country(self._country_popup_matches[index])
        return "break"

    def _country_back_to_search(self, event=None):
        self._country_search.focus_set()
        self._country_search.delete(max(0, self._country_search.index("end") - 1), "end")
        self._update_country_popup()
        return "break"

    def _country_type_from_list(self, event):
        if event.char and event.char.isprintable() and not (event.state & 0xC):
            self._country_search.focus_set()
            self._country_search.insert("end", event.char)
            self._update_country_popup()
            return "break"
        return None

    def _country_escape(self, event=None):
        self._close_country_popup(restore_focus=True)
        return "break"

    def _choose_country(self, label):
        if label not in self._country_choices:
            return
        self._close_country_popup()
        self.country_var.set(label)
        self.on_country_selected()

    def _country_outside_click(self, event):
        if self._country_popup is None or not self._country_popup.winfo_exists():
            return
        # Buttons elsewhere in the main window should work normally on the
        # first click: close, but never grab/re-route that click.
        if event.widget is not self.country:
            self._close_country_popup()

    def _country_popup_focus_out(self, event=None):
        if self._country_popup is None:
            return
        popup = self._country_popup
        def check_focus():
            if self._country_popup is not popup or not popup.winfo_exists():
                return
            try:
                focused = str(self.root.tk.call("focus"))
                if focused and (focused == str(popup) or focused.startswith(str(popup) + ".")):
                    return
            except tk.TclError:
                pass
            self._close_country_popup()
        self.root.after(100, check_focus)

    def _close_country_popup(self, restore_focus=False):
        popup = self._country_popup
        self._country_popup = None
        self._country_popup_matches = []
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except tk.TclError:
                pass
        if restore_focus and self.country.winfo_exists():
            self.country.focus_set()

    def on_country_selected(self, event=None):
        """A real combobox choice starts a focused search, not just a cache filter."""
        selected = self.country_code()
        self.pending_country = selected if selected else None
        if self.pending_country and not self.checking:
            self.auto_pending_keys.clear()
        if self.country_refresh_after is not None:
            self.root.after_cancel(self.country_refresh_after)
            self.country_refresh_after = None
        if self.pending_country:
            self.country_refresh_after = self.root.after(250, self._start_pending_country_refresh)

    def _start_pending_country_refresh(self):
        self.country_refresh_after = None
        if not self.pending_country or self.pending_country != self.country_code():
            return
        if self.busy or self.checking:
            # finish_refresh or finish_check starts this request after the current operation.
            return
        if self.start_after is not None:
            self.root.after_cancel(self.start_after)
            self.start_after = None
        self.auto_pending_keys.clear()
        self.pending_country = None
        self.start_refresh()

    def start_refresh(self):
        if self.busy or self.checking:
            return
        sources = load_sources()
        if not sources:
            messagebox.showwarning(APP_NAME, (f"Нет источников. Проверьте {SOURCES_PATH}" if self.settings["language"] == "ru" else f"No sources. Check {SOURCES_PATH}"))
            return
        if self.start_after is not None:
            self.root.after_cancel(self.start_after)
            self.start_after = None
        self.auto_pending_keys.clear()
        self.auto_total = 0
        self.fetch_country = self.country_code()
        if self.fetch_country:
            sources = country_sources(self.fetch_country) + sources
        self.busy = True
        self.refresh_button.configure(state="disabled")
        self.set_message((f"Загрузка источников: {len(sources)}…" if self.settings["language"] == "ru" else f"Loading {len(sources)} sources…"))
        self.last_auto_attempt = time.monotonic()
        threading.Thread(target=self.fetch_worker,
                         args=(sources, self.settings["source_timeout"]), daemon=True).start()

    def fetch_worker(self, sources, timeout=FETCH_TIMEOUT):
        successes = 0
        merged = {}
        failures = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {pool.submit(fetch_source, src, timeout): src for src in sources}
            for future in as_completed(jobs):
                src = jobs[future]
                try:
                    name, items = future.result()
                    successes += 1
                    for r in items:
                        merge_records(merged, r)
                    # Show each downloaded source immediately. Only the Tk
                    # thread touches the visible database or its widgets.
                    for offset in range(0, len(items), 1500):
                        self.events.put(("fetch_partial", (name, items[offset:offset + 1500])))
                    self.events.put(("info", f"{name}: {len(items)} записей; всего {len(merged)}" if self.settings["language"] == "ru" else f"{name}: {len(items)} records; total {len(merged)}"))
                except Exception as e:
                    if src in country_sources(getattr(self, "fetch_country", None)) and getattr(e, "code", None) == 404:
                        continue  # Country shard is empty today, not a broken global source.
                    failures.append(f"{src[0]}: {str(e)[:90]}")
                    self.events.put(("info", f"Ошибка {src[0]}: {str(e)[:65]}" if self.settings["language"] == "ru" else f"Error {src[0]}: {str(e)[:65]}"))
        self.events.put(("fetch_done", (merged, successes, failures)))

    def show_source_as_it_arrives(self, payload):
        """Preview discovery before verification; do not mark an address working."""
        name, items = payload
        preferred = getattr(self, "fetch_country", None)
        max_rows = self.settings["max_proxies"]
        # Old cached rows may fill the limit. Reserve room for fresh matches
        # in a focused country search without losing any favorite records.
        focused_count = sum(r["country"] == preferred and not r.get("archived")
                            for r in self.records.values()) if preferred else 0
        changed = False
        for incoming in items:
            key = incoming["key"]
            if key in self.records:
                old = self.records[key]
                merge_records(self.records, incoming)
                if old.get("archived"):
                    old["archived"] = False
                changed = True
            elif (not max_rows or len(self.records) < max_rows
                  or (preferred and incoming["country"] == preferred
                      and focused_count < max_rows)):
                self.records[key] = dict(incoming)
                if key in self.history:
                    self.records[key].update(self.history[key])
                if preferred and incoming["country"] == preferred:
                    focused_count += 1
                changed = True
        if changed:
            self.update_countries()
            self.schedule_render()
            self.set_message((f"{name}: получено {len(items)} · прокси уже в таблице · проверка впереди"
                              if self.settings["language"] == "ru" else
                              f"{name}: received {len(items)} · proxies shown now · verification queued"))

    def finish_refresh(self, payload):
        merged, successes, failures = payload
        self.busy = False
        self.refresh_button.configure(state="normal")
        if successes:
            for k, row in merged.items():
                old = self.records.get(k)
                if old:
                    row["favorite"] = old.get("favorite", False)
                    row["status"], row["checked"] = old["status"], old["checked"]
                    row["confirmed"] = old.get("confirmed", 0)
                    if row["latency"] is None and old["status"] == "Online":
                        row["latency"] = old["latency"]
                streak = self.history.get(k)
                if streak and validated_streak(streak):
                    row.update(streak)
            # A country is a property of the IP; reuse known metadata for
            # protocol/port variants originating from TXT-only lists.
            geo_by_ip = {r["ip"]: (r["country"], r["city"]) for r in merged.values()
                         if r["country"]}
            for r in merged.values():
                if not r["country"] and r["ip"] in geo_by_ip:
                    r["country"], r["city"] = geo_by_ip[r["ip"]]
            merged = trim_proxy_pool(merged, self.records, self.settings["max_proxies"],
                                     getattr(self, "fetch_country", None))
            for key, old in self.records.items():
                if old.get("favorite") and key not in merged:
                    archived = dict(old)
                    archived["archived"] = True
                    archived["status"] = "Not checked"
                    archived["checked"] = ""
                    archived["latency"] = None
                    merged[key] = archived
            self.records = merged
            self.last_refresh = datetime.now().strftime("%d.%m.%Y %H:%M")
            self.update_countries()
            self.refresh_view()
            self.save_cache()
            focused = getattr(self, "fetch_country", None)
            matching = sum(r["country"] == focused and not r.get("archived") for r in merged.values())
            if focused:
                title = (f"{country_name(focused, 'ru')}: найдено {matching} · запускается проверка"
                         if self.settings["language"] == "ru" else
                         f"{country_name(focused)}: {matching} collected · starting verification")
            else:
                title = (f"Собрано: {len(merged)} · запускается двойная проверка" if self.settings["language"] == "ru"
                         else f"Collected: {len(merged)} · starting double verification")
            self.set_message(title + ((f" · ошибок источников: {len(failures)}"
                                       if self.settings["language"] == "ru" else
                                       f" · source errors: {len(failures)}") if failures else ""))
            self.checked_this_collection = 0
            self.collection_limit = self.check_limit()
            # Snapshot all eligible addresses for this collection, not just the
            # first checks_per_batch rows. Check in small consecutive stages.
            focused = getattr(self, "fetch_country", None)
            country_only = bool(focused and self.settings["check_selected_country"])
            self.auto_pending_keys = {
                key for key, row in self.records.items()
                if not row.get("archived") and not self.is_fresh(row)
                and (not country_only or row["country"] == focused)
            }
            self.auto_total = len(self.auto_pending_keys)
            if self.pending_country and self.pending_country != getattr(self, "fetch_country", None):
                self.country_refresh_after = self.root.after(70, self._start_pending_country_refresh)
            else:
                if self.pending_country == getattr(self, "fetch_country", None):
                    self.pending_country = None
                if self.collection_limit and self.settings["auto_check"]:
                    self.start_after = self.root.after(60, lambda: self.start_check(auto=True))
        else:
            self.auto_pending_keys.clear()
            self.auto_total = 0
            self.set_message("Sources unavailable. Previous cache is retained.")
            if self.pending_country and self.pending_country != getattr(self, "fetch_country", None):
                self.country_refresh_after = self.root.after(70, self._start_pending_country_refresh)
        if failures:
            messagebox.showwarning(APP_NAME, self.t("Some sources could not be loaded:") + "\n\n" +
                                   "\n".join(failures[:15]))

    def update_countries(self, preferred=None):
        # Country selections are localized labels with an immutable ISO code in parentheses.
        selected = self.country_code() if preferred is None else preferred
        codes = sorted({row["country"] for row in self.records.values() if row["country"]})
        catalog = set(COUNTRIES) | set(COUNTRIES_RU) | set(codes)
        catalog.discard("ZZ")
        ordered = sorted(catalog, key=lambda c: (country_name(c, self.settings["language"]).casefold(), c))
        choices = [self.t("All countries")] + [country_label(c, self.settings["language"]) for c in ordered]
        if any(not r["country"] for r in self.records.values()):
            choices.append(self.t("Unknown"))
        self._country_choices = choices
        # Incoming source results may rebuild the catalog while the popup is
        # open. Only update its list; never replace the typed search text.
        self._update_country_popup()
        if selected in catalog:
            self.country_var.set(country_label(selected, self.settings["language"]))
        elif selected == "" and self.t("Unknown") in choices:
            self.country_var.set(self.t("Unknown"))
        else:
            self.country_var.set(self.t("All countries"))
        self.country["values"] = choices

    def schedule_render(self):
        if self.render_after is not None:
            self.root.after_cancel(self.render_after)
        self.render_after = self.root.after(100 if self.busy else 180, self.refresh_view)

    def check_limit(self):
        return self.settings["checks_per_batch"]

    def candidates(self, status_filter=False, country_filter=True):
        """Search/country/protocol filters also apply before verification."""
        needle = self.search_var.get().strip().casefold()
        required_days = self.stability_days() if status_filter else 0
        country = self.country_code()
        proto = self.protocol_choice()
        result = []
        for r in self.records.values():
            if r.get("archived"):
                continue
            if required_days and observed_days(r) < required_days:
                continue
            if self.only_favorites.get() and not r.get("favorite"):
                continue
            if country_filter and country and r["country"] != country:
                continue
            if country_filter and country == "" and r["country"]:
                continue
            if proto != "all protocols" and r["protocol"] != proto:
                continue
            if needle and needle not in self.searchable_ui(r):
                continue
            if status_filter and self.quality_choice() != "All statuses" and (self.quality(r) != self.quality_choice()):
                continue
            result.append(r)
        return result

    def filtered(self):
        status = self.quality_choice()
        required_days = self.stability_days()
        result = []
        for r in self.records.values():
            if required_days and observed_days(r) < required_days:
                continue
            # The explicit exception for starred proxies also applies if the
            # older "Current only" checkbox happens to be enabled.
            if (r.get("archived") and self.only_current.get()
                    and not (self.hide_outdated_except_favorites.get() and r.get("favorite"))):
                continue
            if self.only_favorites.get() and not r.get("favorite"):
                continue
            country = self.country_code()
            if country is not None and country != "" and r["country"] != country:
                continue
            if country == "" and r["country"]:
                continue
            if self.protocol_choice() != "all protocols" and r["protocol"] != self.protocol_choice():
                continue
            if self.search_var.get().strip().casefold() not in self.searchable_ui(r):
                continue
            quality = self.quality(r)
            if (self.hide_outdated_except_favorites.get() and not r.get("favorite")
                    and is_outdated(r, quality)):
                continue
            if status != "All statuses":
                if status != quality:
                    continue
            else:
                if self.only_good.get() and quality not in ("Excellent", "Good"):
                    continue
                if self.only_excellent.get() and quality != "Excellent":
                    continue
            result.append(r)
        col = self.sort_col
        def sort_value(r):
            quality = self.quality(r)
            v = proxy_address(r) if col == "address" else (
                r["protocol"] if col == "protocol" else
                country_name(r["country"], self.settings["language"]) if col == "country" else
                r["city"] if col == "city" else r["latency"] if col == "latency" else
                quality if col == "status" else
                observed_days(r) if col == "stability" else
                r.get("checked", "") if col == "checked" else
                r.get("archived", False) if col == "fresh" else ", ".join(r["sources"]))
            return (v is None, v.casefold() if isinstance(v, str) else v)
        result.sort(key=sort_value, reverse=self.sort_reverse)
        return result

    def sort_by(self, col):
        if self.sort_col == col:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_col, self.sort_reverse = col, False
        self.schedule_render()

    def refresh_view(self):
        pending = self.render_after
        self.render_after = None
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except tk.TclError:
                pass
        if self.batch_after is not None:
            self.root.after_cancel(self.batch_after)
            self.batch_after = None
        self.visible = self.filtered()
        self.selection_to_restore = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        self.update_stats()
        self.render_batch(0)

    def render_batch(self, start):
        for index, r in enumerate(self.visible[start:start + 250], start):
            country = r["country"] or "—"
            self.tree.insert("", "end", iid=r["key"], values=(
                "★" if r.get("favorite") else "☆", proxy_address(r), "⧉", r["protocol"].upper(),
                country_label(country, self.settings["language"]) if country != "—" else self.t("Unknown"),
                r["city"] if r["city"].lower() != "unknown" else "—",
                r["latency"] if r["latency"] is not None else "—",
                self.t(self.quality(r)),
                stability_display(r, self.settings["language"]),
                r["checked"].replace("T", " ")[5:16] if r["checked"] else "—",
                self.t("Archived" if r.get("archived") else "In lists"),
                ", ".join(r["sources"])), tags=("odd" if index % 2 else "even",))
            if r["key"] in self.selection_to_restore:
                self.tree.selection_add(r["key"])
        if start + 250 < len(self.visible):
            self.batch_after = self.root.after(1, lambda: self.render_batch(start + 250))
        else:
            self.batch_after = None

    def update_stats(self):
        good = sum(self.quality(r) in ("Excellent", "Good")
                   for r in self.records.values())
        pending = sum(not self.is_fresh(r) and not r.get("archived") for r in self.records.values())
        favorites = sum(bool(r.get("favorite")) for r in self.records.values())
        self.stats.configure(text=f"{self.t('Collected:')} {len(self.records):,} · {self.t('Good:')} {good:,} · "
                                  f"{self.t('Awaiting check:')} {pending:,} · {self.t('Shown:')} {len(self.visible):,} · "
                                  f"★ {favorites:,} · {self.t('Updated:')} {self.last_refresh or '—'}")

    def selected_rows(self):
        keys = self.tree.selection()
        return [self.records[k] for k in keys if k in self.records]

    def copy_rows(self, rows, with_scheme=False):
        if not rows:
            self.set_message("Select a proxy first")
            return
        text = "\n".join(url_for(r) if with_scheme else proxy_address(r) for r in rows)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            self.set_message(f"{self.t('Copied:')} {len(rows)} · {self.t('with protocol') if with_scheme else 'IP:PORT'}")
        except tk.TclError as e:
            self.set_message(f"{self.t('Clipboard unavailable:')} {e}")

    def copy_selected(self, event=None, with_scheme=False):
        self.copy_rows(self.selected_rows(), with_scheme=with_scheme)
        return "break" if event is not None else None

    def copy_working(self):
        rows = [r for r in self.visible if self.quality(r)
                in ("Excellent", "Good")]
        if not rows:
            self.set_message("No verified working proxies match the current filter")
        else:
            self.copy_rows(rows)

    def toggle_favorite(self, keys):
        keys = [key for key in keys if key in self.records]
        if not keys:
            self.set_message("Select a proxy first")
            return
        # A mixed selection is added to favorites; an all-favorite selection is removed.
        to_favorite = not all(self.records[key].get("favorite") for key in keys)
        for key in keys:
            self.records[key]["favorite"] = to_favorite
            if self.tree.exists(key):
                values = list(self.tree.item(key, "values"))
                values[0] = "★" if to_favorite else "☆"
                self.tree.item(key, values=values)
        self.save_favorites()
        self.update_stats()
        self.set_message(f"{self.t('Added to favorites' if to_favorite else 'Removed from favorites')}: {len(keys)}")
        if self.only_favorites.get() or self.hide_outdated_except_favorites.get():
            self.schedule_render()

    def toggle_selected_favorites(self):
        self.toggle_favorite([r["key"] for r in self.selected_rows()])

    def on_table_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        key = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not key or key not in self.records:
            return None
        if column == "#1":
            now = time.monotonic()
            previous_key, previous_time = self.last_star_click
            if previous_key == key and now - previous_time < 0.4:
                return "break"
            self.last_star_click = (key, now)
            self.toggle_favorite([key])
            return "break"
        if column in ("#2", "#3"):
            self.copy_rows([self.records[key]])
            return "break"
        return None

    def on_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        key = self.tree.identify_row(event.y)
        if key and key in self.records:
            if self.tree.identify_column(event.x) not in ("#1", "#2", "#3"):
                self.copy_rows([self.records[key]])
        return "break"

    def show_context_menu(self, event):
        key = self.tree.identify_row(event.y)
        if not key or key not in self.records:
            return
        if key not in self.tree.selection():
            self.tree.selection_set(key)
        self.context_key = key
        self.menu.delete(0, "end")
        self.menu.add_command(label=self.t("⧉  Copy IP:PORT"), command=lambda: self.copy_rows([self.records[key]]))
        self.menu.add_command(label=self.t("⧉  Copy with protocol"), command=lambda: self.copy_rows([self.records[key]], True))
        self.menu.add_command(label=self.t("Copy selection"), command=self.copy_selected)
        self.menu.add_command(label=self.t("✓  Copy working"), command=self.copy_working)
        self.menu.add_separator()
        self.menu.add_command(label=self.t("★  Favorite: add / remove"), command=self.toggle_selected_favorites)
        self.menu.add_command(label=self.t("✓  Verify selected"), command=self.start_check)
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def select_all_visible(self, event=None):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def favorite_shortcut(self, event=None):
        self.toggle_selected_favorites()
        return "break"

    def start_check(self, auto=False):
        if self.checking or self.busy:
            if not auto:
                self.set_message("Wait for the current operation to finish")
            return
        limit = self.check_limit()
        if not limit:
            return
        if auto:
            if self.settings["auto_check_all"]:
                limit = min(limit, len(self.auto_pending_keys))
            else:
                limit = max(0, self.collection_limit - self.checked_this_collection)
        if not limit:
            return
        selected = self.selected_rows() if not auto else []
        if selected:
            rows = [r for r in selected if not r.get("archived")][:limit]
        else:
            if auto:
                # Automatic collection ignores UI search, favorites and protocol
                # filters: they affect visibility, not whether addresses get tested.
                rows = [self.records[key] for key in self.auto_pending_keys
                        if key in self.records and not self.records[key].get("archived")]
                if not self.settings["auto_check_all"]:
                    rows = [r for r in rows if not self.is_fresh(r)]
            else:
                rows = [r for r in self.candidates(status_filter=True) if not self.is_fresh(r)]
            # Recheck maturing historical candidates first, then never-tested rows.
            check_time = utc_now()
            rows.sort(key=lambda r: (0 if history_check_due(r, check_time) else
                                      1 if not r.get("checked") else 2,
                                      not r.get("favorite", False),
                                      -len(r["sources"]),
                                      r["latency"] if r["latency"] is not None else 100_000))
            rows = rows[:limit]
        if not rows:
            self.set_message("No proxies are awaiting checks; refresh the lists later")
            return
        self.stop_checks.clear()
        self.checking = True
        self.check_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        if auto and self.settings["auto_check_all"]:
            self.set_message((f"Проверка {self.checked_this_collection}/{self.auto_total} · "
                              f"следующая партия {len(rows)}" if self.settings["language"] == "ru"
                              else f"Checking {self.checked_this_collection}/{self.auto_total} · "
                                   f"next stage {len(rows)}"))
        else:
            self.set_message((f"Двойная проверка {len(rows)} прокси через {TEST_HOST}…" if self.settings["language"] == "ru" else f"Double-checking {len(rows)} proxies via {TEST_HOST}…"))
        threading.Thread(target=self.check_worker,
                         args=(list(rows), auto, self.settings["parallel_checks"],
                               self.settings["test_timeout"]), daemon=True).start()

    def check_worker(self, rows, auto=False, workers=12, timeout=TEST_TIMEOUT):
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(verify_proxy, r, timeout): r["key"] for r in rows}
            for future in as_completed(futures):
                if self.stop_checks.is_set():
                    for other in futures:
                        other.cancel()
                    break
                key = futures[future]
                if not future.cancelled():
                    status, latency = future.result()
                    done += 1
                    self.events.put(("checked", (key, status, latency, done, len(rows))))
        self.events.put(("check_done", (done, auto)))

    def stop_check(self):
        self.stop_checks.set()
        if self.start_after is not None:
            self.root.after_cancel(self.start_after)
            self.start_after = None
        self.stop_button.configure(state="disabled")
        self.set_message("Stopping after current checks finish…")

    def finish_check(self, payload):
        done, auto = payload
        if auto:
            self.checked_this_collection += done
        self.checking = False
        self.check_button.configure(state="normal")
        self.refresh_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.refresh_view()
        self.save_cache()
        self.save_history()
        remaining = len(self.auto_pending_keys)
        good = sum(self.quality(r) in ("Excellent", "Good") for r in self.records.values())
        if auto and self.settings["auto_check_all"]:
            self.set_message((f"Проверено {self.checked_this_collection}/{self.auto_total} · "
                              f"осталось {remaining} · хороших сейчас {good}"
                              if self.settings["language"] == "ru" else
                              f"Checked {self.checked_this_collection}/{self.auto_total} · "
                              f"remaining {remaining} · good now {good}")
                             + ((" · остановлено" if self.settings["language"] == "ru" else " · stopped")
                                if self.stop_checks.is_set() else ""))
        else:
            self.set_message((f"Проверено дважды: {done} · рабочих сейчас " if self.settings["language"] == "ru" else f"Double-checked {done} · good now ")
                             + str(good)
                             + ((" · остановлено" if self.settings["language"] == "ru" else " · stopped")
                                if self.stop_checks.is_set() else ""))
        if self.pending_country:
            self.auto_pending_keys.clear()
            self.country_refresh_after = self.root.after(70, self._start_pending_country_refresh)
        elif (auto and self.settings["auto_check"] and self.settings["auto_check_all"]
              and not self.stop_checks.is_set() and remaining):
            self.start_after = self.root.after(90, lambda: self.start_check(auto=True))

    def export(self, kind):
        if not self.visible:
            messagebox.showinfo(APP_NAME, self.t("No proxies to export"))
            return
        ext = ".csv" if kind == "csv" else ".txt"
        path = filedialog.asksaveasfilename(defaultextension=ext, initialfile="proxy_atlas" + ext,
                                            filetypes=[("CSV", "*.csv")] if kind == "csv" else
                                            [("Text file", "*.txt")])
        if not path:
            return
        try:
            if kind == "txt":
                with open(path, "w", encoding="utf-8", newline="\n") as file:
                    file.write("\n".join(url_for(r) for r in self.visible) + "\n")
            else:
                with open(path, "w", encoding="utf-8-sig", newline="") as file:
                    writer = csv.writer(file)
                    writer.writerow(("url", "ip", "port", "protocol", "country_code",
                                     "country_name_ru", "city", "latency_ms", "status", "observed_days",
                                     "sources", "favorite", "archived"))
                    for r in self.visible:
                        writer.writerow((url_for(r), r["ip"], r["port"], r["protocol"],
                                         r["country"], country_name(r["country"], "ru"),
                                         r["city"], r["latency"] if r["latency"] is not None else "",
                                         r["status"], observed_days(r), "; ".join(r["sources"]),
                                         r.get("favorite", False), r.get("archived", False)))
            self.set_message((f"Экспортировано прокси: {len(self.visible)}" if self.settings["language"] == "ru" else f"Exported {len(self.visible)} proxies"))
        except OSError as e:
            messagebox.showerror(APP_NAME, f"{self.t('Export failed:')} {e}")

    def poll_events(self):
        for _ in range(200):
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "info":
                self.set_message(value)
            elif event == "fetch_partial":
                self.show_source_as_it_arrives(value)
            elif event == "fetch_done":
                self.finish_refresh(value)
            elif event == "checked":
                key, status, latency, done, total = value
                if key in self.records:
                    self.auto_pending_keys.discard(key)
                    record_check_history(self.records[key], status == "Online")
                    self.records[key]["status"] = status
                    self.records[key]["checked"] = datetime.now().isoformat(timespec="seconds")
                    self.records[key]["latency"] = latency
                    self.records[key]["confirmed"] = 2 if status == "Online" else 0
                    streak = validated_streak(self.records[key])
                    if streak:
                        self.history[key] = streak
                    else:
                        self.history.pop(key, None)
                if done == 1 or done % 10 == 0 or done == total:
                    if self.settings["auto_check_all"] and self.auto_total:
                        self.set_message((f"Проверено {self.checked_this_collection + done}/{self.auto_total}"
                                          if self.settings["language"] == "ru" else
                                          f"Checked {self.checked_this_collection + done}/{self.auto_total}"))
                    else:
                        self.set_message(f"{self.t('Double verification:')} {done}/{total}")
                    self.schedule_render()
            elif event == "check_done":
                self.finish_check(value)
            elif event == "tray_show":
                self.show_from_tray()
            elif event == "tray_refresh":
                self.start_refresh()
            elif event == "tray_exit":
                self.exit_app()
                return
            elif event == "update_download_done":
                if self.updates_window is not None and self.updates_window.winfo_exists():
                    self.download_button.configure(state="normal")
                self.update_queued(value)
            elif event == "update_download_error":
                if self.updates_window is not None and self.updates_window.winfo_exists():
                    self.download_button.configure(state="normal")
                    self.update_status.set(self.t("Could not download update"))
                messagebox.showerror(APP_NAME, value, parent=self.root)
        self.poll_after = self.root.after(80, self.poll_events)

    def auto_refresh_tick(self):
        if (self.auto_on.get() and not self.busy and not self.checking
                and time.monotonic() - self.last_auto_attempt >= self.settings["refresh_minutes"] * 60):
            if not self.last_refresh:
                self.start_refresh()
            else:
                try:
                    elapsed = datetime.now() - datetime.strptime(self.last_refresh, "%d.%m.%Y %H:%M")
                    if elapsed.total_seconds() >= self.settings["refresh_minutes"] * 60:
                        self.start_refresh()
                except ValueError:
                    self.start_refresh()
        self.auto_after = self.root.after(10_000, self.auto_refresh_tick)

    def on_close(self):
        if not self.settings["close_to_tray"]:
            self.exit_app()
        else:
            self.hide_to_tray()

    def exit_app(self):
        if self._closing:
            return
        self._closing = True
        self.stop_checks.set()
        self.save_cache_before_exit()
        self.save_history()
        self.save_favorites()
        self._tray.stop()
        if self.updates_window is not None and self.updates_window.winfo_exists():
            self.updates_window.destroy()
        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.destroy()
        self._close_country_popup()
        for ident in (self.render_after, self.batch_after, self.poll_after, self.auto_after,
                      self.start_after, self.minimize_after, self.country_refresh_after):
            if ident is not None:
                try:
                    self.root.after_cancel(ident)
                except tk.TclError:
                    pass
        self.root.destroy()


def show_splash(root):
    """Small native, frameless Tk splash; never opens a browser or a local web server."""
    splash = tk.Toplevel(root)
    splash.overrideredirect(True)
    width, height = 650, 350
    x = max(0, (root.winfo_screenwidth() - width) // 2)
    y = max(0, (root.winfo_screenheight() - height) // 2)
    splash.geometry(f"{width}x{height}+{x}+{y}")
    splash.configure(bg="#100a07")
    canvas = tk.Canvas(splash, width=width, height=height, bg="#100a07", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_rectangle(2, 2, width - 3, height - 3, outline="#703514", width=2)
    canvas.create_rectangle(0, height - 8, width, height, fill="#ff8213", outline="")
    canvas.create_rectangle(290, 64, 600, 66, fill="#a04c19", outline="")
    try:
        splash.logo = tk.PhotoImage(file=str(TRAY_IMAGE))
        canvas.create_image(160, 173, image=splash.logo)
    except tk.TclError:
        pass
    canvas.create_text(335, 98, anchor="w", text="PROXY", fill="#fff4e8",
                       font=("Segoe UI", 33, "bold"))
    canvas.create_text(335, 143, anchor="w", text="ATLAS", fill="#ff931e",
                       font=("Segoe UI", 34, "bold"))
    try:
        language = load_settings_file(SETTINGS_PATH)["language"]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        language = "en"
    canvas.create_text(335, 205, anchor="w", text="ПРИЛОЖЕНИЕ ДЛЯ WINDOWS" if language == "ru" else "DESKTOP APPLICATION", fill="#ffb46a",
                       font=("Segoe UI", 10, "bold"))
    canvas.create_text(335, 235, anchor="w", text="Сбор и проверка прокси" if language == "ru" else "Collect and verify proxies", fill="#dfbea5",
                       font=("Segoe UI", 11))
    canvas.create_text(335, 285, anchor="w", text=f"Версия {APP_VERSION}  ·  Запуск…" if language == "ru" else f"Version {APP_VERSION}  ·  Starting…", fill="#a88b7a",
                       font=("Segoe UI", 9))
    splash.update_idletasks()
    return splash


def main():
    root = tk.Tk()
    root.withdraw()
    splash = show_splash(root)
    app = App(root)
    def reveal():
        if splash.winfo_exists():
            splash.destroy()
        root.deiconify()
        root.lift()
    root.after(900, reveal)
    if not app.records:
        root.after(500, app.start_refresh)
    else:
        # Revalidate the previous database: cached success is not permanent.
        if app.settings["auto_check"]:
            root.after(800, lambda: app.start_check(auto=False))
    root.mainloop()


if __name__ == "__main__":
    main()

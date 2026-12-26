"""MSFS 2024 Flight Assistant (Windows).

Includes live SimConnect tracking, line/fuel triggers, PLN/text flight plans,
MSFS-native airport facility overlays, taxiway route assistance with auto-find
nearest airport, live RainViewer precipitation radar checkmark in toolbar,
OpenSky ADS-B + FlightAware route lookup, SID/STAR/ILS charts, normal/emergency
aircraft checklists with auto-detection & search, dedicated METAR tab,
crosswind calculator, and ultra-retro tacky buttons & checkboxes.
"""
import ctypes
import heapq
import io
import json
import math
import os
import re
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from ctypes import wintypes
from tkinter import filedialog, font as tkfont, messagebox, ttk

from PIL import Image, ImageDraw, ImageOps, ImageTk
import tkintermapview
from SimConnect import AircraftRequests, SimConnect
from facilities import SimConnectFacilityClient


# -----------------------------------------------------------------------------
# Microsoft SimConnect SDK DLL discovery
# -----------------------------------------------------------------------------
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
RESOURCE_DIR = getattr(sys, "_MEIPASS", APP_DIR)


def discover_simconnect_sdk_dll(preferred_path=""):
    candidates = []

    def add_candidate(value):
        value = os.path.expandvars(os.path.expanduser(str(value or "").strip().strip('"')))
        if not value:
            return
        if os.path.isdir(value):
            candidates.extend([
                os.path.join(value, "SimConnect SDK", "lib", "SimConnect.dll"),
                os.path.join(value, "lib", "SimConnect.dll"),
            ])
        elif value.lower().endswith(".dll"):
            candidates.append(value)

    add_candidate(preferred_path)
    add_candidate(os.path.join(APP_DIR, "SimConnect.dll"))
    add_candidate(os.environ.get("SIMCONNECT_DLL", ""))

    for variable in ("MSFS2024_SDK", "MSFS_SDK", "MSFS2020_SDK"):
        add_candidate(os.environ.get(variable, ""))

    home = os.path.expanduser("~")
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    for root in (
        r"C:\MSFS 2024 SDK",
        r"C:\MSFS SDK",
        r"C:\MSFS2024 SDK",
        os.path.join(home, "MSFS 2024 SDK"),
        os.path.join(local_app_data, "MSFS 2024 SDK") if local_app_data else "",
    ):
        add_candidate(root)

    seen = set()
    for candidate in candidates:
        candidate = os.path.abspath(candidate)
        key = os.path.normcase(candidate)
        if key in seen or not os.path.isfile(candidate):
            continue
        seen.add(key)
        try:
            library = ctypes.WinDLL(candidate)
            has_add = hasattr(library, "SimConnect_AddToFacilityDefinition")
            has_request = (hasattr(library, "SimConnect_RequestFacilityData_EX1") or
                           hasattr(library, "SimConnect_RequestFacilityData"))
            if has_add and has_request:
                return candidate
        except (OSError, AttributeError):
            continue
    return ""


# -----------------------------------------------------------------------------
# Windows key handling
# -----------------------------------------------------------------------------
user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
WNDENUM = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUM, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = user32.IsIconic.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetForegroundWindow.restype = wintypes.HWND
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HWND]


def find_msfs():
    found = []

    def check(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc = kernel32.OpenProcess(0x1000, False, pid.value)
            if proc:
                buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                    if buf.value.lower().endswith("flightsimulator2024.exe"):
                        found.append(hwnd)
                kernel32.CloseHandle(proc)
        return True

    user32.EnumWindows(WNDENUM(check), 0)
    return found[0] if found else None


def focus(hwnd):
    for _ in range(3):
        if user32.GetForegroundWindow() == hwnd:
            return True
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)
        user32.keybd_event(0x12, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, 2, 0)
        time.sleep(0.35)
    return user32.GetForegroundWindow() == hwnd


def send(keys):
    extended = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x6F, 0xA3, 0xA5, 0x5B, 0x5C}

    def one(vk, up):
        flags = (1 if vk in extended else 0) | (2 if up else 0)
        user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), flags, 0)

    for vk, _ in keys:
        one(vk, False)
    time.sleep(0.15)
    for vk, _ in reversed(keys):
        one(vk, True)


def key_text(keys):
    return " + ".join(name for _, name in keys)


def http_get_json(url, timeout=8, headers=None):
    hdrs = {"User-Agent": "MSFS2024FlightAssistant/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


# -----------------------------------------------------------------------------
# Themes & Geospatial Helpers
# -----------------------------------------------------------------------------
THEMES = {
    "Dark": dict(BG="#090d16", CARD="#111827", TEXT="#f1f5f9", MUTED="#94a3b8", FIELD="#070a12"),
    "Light": dict(BG="#eef3fb", CARD="#ffffff", TEXT="#0f172a", MUTED="#475569", FIELD="#f8faff"),
    "Retro": dict(BG="#d6d2c4", CARD="#e6e2d5", TEXT="#1b1c18", MUTED="#55544b", FIELD="#f4f1e6"),
}
BG, CARD, TEXT, MUTED, FIELD = THEMES["Retro"].values()

MODERN = {
    "Dark": dict(
        accent="#38bdf8",
        accent2="#818cf8",
        glow="#0ea5e9",
        border="#233049",
        top="#192336",
        bottom="#111827",
        hover="#1e2b44",
        pill_bg="#0b1120",
        pill_border="#283856",
        fuel_ok="#10b981",
        fuel_ok2="#34d399",
        fuel_low="#f43f5e",
        fuel_low2="#fb7185",
    ),
    "Light": dict(
        accent="#0284c7",
        accent2="#6366f1",
        glow="#38bdf8",
        border="#cbd5e1",
        top="#ffffff",
        bottom="#f1f5f9",
        hover="#e0f2fe",
        pill_bg="#e2e8f0",
        pill_border="#cbd5e1",
        fuel_ok="#059669",
        fuel_ok2="#10b981",
        fuel_low="#e11d48",
        fuel_low2="#f43f5e",
    ),
}

PINK, BLUE, GREEN, AMBER, RED = "#e879f9", "#3b82f6", "#10b981", "#f59e0b", "#f43f5e"
ESC = [(0x1B, "Esc")]
MODS = {"Control_L": 0xA2, "Control_R": 0xA3, "Shift_L": 0xA0, "Shift_R": 0xA1,
        "Alt_L": 0xA4, "Alt_R": 0xA5}
PLANE = [(32, 2), (36, 8), (37, 24), (61, 38), (61, 44), (37, 37), (36, 50), (45, 57), (45, 61), (32, 57),
         (19, 61), (19, 57), (28, 50), (27, 37), (3, 44), (3, 38), (27, 24), (28, 8)]
DMS = re.compile(r"([NS])\s*(\d+)\D+?(\d+)\D+?([\d.]+)\D*?,\s*([EW])\s*(\d+)\D+?(\d+)\D+?([\d.]+)")
ICAO_RE = re.compile(r"^[A-Z0-9]{4}$")

KNOWN_AIRPORTS = [
    ("EGLL", 51.4700, -0.4543), ("EGKK", 51.1537, -0.1821), ("EGSS", 51.8850, 0.2350),
    ("EGGW", 51.8747, -0.3683), ("EGLC", 51.5053, 0.0553), ("EGCC", 53.3537, -2.2750),
    ("EGPH", 55.9500, -3.3725), ("EGPF", 55.8719, -4.4331), ("EGBB", 52.4539, -1.7480),
    ("EGSC", 52.2050, 0.1750), ("EGNT", 55.0375, -1.6917), ("EGNX", 52.8311, -1.3281),
    ("EIDW", 53.4213, -6.2701), ("EHAM", 52.3086, 4.7639), ("LFPG", 49.0097, 2.5479),
    ("LFPO", 48.7233, 2.3794), ("EDDF", 50.0379, 8.5622), ("EDDM", 48.3538, 11.7861),
    ("EDDB", 52.3667, 13.5033), ("LEMD", 40.4719, -3.5626), ("LEBL", 41.2971, 2.0785),
    ("LIRF", 41.8003, 12.2389), ("LIMC", 45.6306, 8.7281), ("LSZH", 47.4647, 8.5492),
    ("LOWW", 48.1103, 16.5697), ("EKCH", 55.6180, 12.6560), ("ESSA", 59.6519, 17.9186),
    ("KJFK", 40.6413, -73.7781), ("KEWR", 40.6895, -74.1745), ("KLGA", 40.7769, -73.8740),
    ("KBOS", 42.3656, -71.0096), ("KIAD", 38.9531, -77.4565), ("KATL", 33.6407, -84.4277),
    ("KMIA", 25.7959, -80.2870), ("KORD", 41.9742, -87.9073), ("KDFW", 32.8998, -97.0403),
    ("KDEN", 39.8561, -104.6737), ("KLAX", 33.9416, -118.4085), ("KSFO", 37.6213, -122.3790),
    ("KSEA", 47.4502, -122.3088), ("KLAS", 36.0840, -115.1537), ("CYYZ", 43.6777, -79.6248),
    ("CYVR", 49.1947, -123.1792), ("OMDB", 25.2532, 55.3657), ("OTHH", 25.2731, 51.6081),
    ("WSSS", 1.3644, 103.9915), ("VHHH", 22.3080, 113.9185), ("RJTT", 35.5494, 139.7798),
    ("RJAA", 35.7647, 140.3864), ("YSSY", -33.9399, 151.1753), ("YMML", -37.6733, 144.8433),
]

COMMON_AIRCRAFT_CHECKLISTS = [
    ("Cessna 172 Skyhawk (G1000 / Classic)", "C172"),
    ("Cessna 152", "C152"),
    ("Cessna 208B Grand Caravan EX", "C208"),
    ("Cessna Citation CJ4", "C25C"),
    ("Cessna Citation Longitude", "C700"),
    ("Beechcraft King Air 350i", "B350"),
    ("Beechcraft Bonanza G36", "BE36"),
    ("Beechcraft Baron G58", "BE58"),
    ("Daher TBM 930", "TBM9"),
    ("Pilatus PC-12", "PC12"),
    ("Cirrus SR22", "SR22"),
    ("Diamond DA40 NG", "DA40"),
    ("Diamond DA62", "DA62"),
    ("Piper PA-28 Cherokee / Archer", "P28A"),
    ("Airbus A320neo", "A20N"),
    ("Airbus A321neo", "A21N"),
    ("Airbus A330-900neo", "A339"),
    ("Airbus A350-900", "A359"),
    ("Boeing 737-800 / MAX 8", "B738"),
    ("Boeing 747-8i", "B748"),
    ("Boeing 777-300ER", "B77W"),
    ("Boeing 787-10 Dreamliner", "B78X"),
    ("ATR 72-600", "AT76"),
    ("Embraer E175 / E190", "E175"),
    ("de Havilland DHC-6 Twin Otter", "DHC6"),
    ("McDonnell Douglas MD-80", "MD82"),
]


# Direct PDF links per type code: (URL, note shown in the status bar).
_BAV = "https://files.bavirtual.co.uk/bavirtual-docstore/om-b/"
_C172 = "https://www.dbq.edu/media/Academics/Aviation/Forms/Cessna-172S---Normal-and-Emergency-Checklists.pdf"
_C152 = "https://www.puc.edu/__data/assets/pdf_file/0004/9058/C152Checklist.pdf"
_C208 = "https://static.elitesecurity.org/uploads/2/2/2299018/c208bproc.pdf"
_SR22 = "https://chestercountyaviation.com/_files/ugd/c1fec2_a3c118cf8b384214b2ffc753d2af86ff.pdf"
_DA40 = "https://wiki.vatsim-scandinavia.org/attachments/245?open=true"
_A320 = "https://github.com/flybywiresim/manuals/raw/master/pdf/A32NX%20Documentation/FBW%20A32NX%20Checklist.pdf"

NORMAL_CHECKLIST_PDFS = {
    "C172": (_C172, "172S"),
    "C152": (_C152, ""),
    "C208": (_C208, "208B"),
    "C25C": ("https://digitalthemepark.com/wp-content/uploads/2021/01/checklist-cj4_workingtitle.pdf", "Working Title CJ4"),
    "TBM9": ("https://simmerdream.com/wp-content/uploads/2020/12/Checklist-TBM930.pdf", "TBM 930"),
    "SR22": (_SR22, ""),
    "DA40": (_DA40, "DA40 NG"),
    "P28A": ("https://ce.mga.edu/aviation/knight-flight/aircraft-information-procedures/docs/Archer_Checklist.pdf", "Archer III"),
    "A20N": (_A320, "FlyByWire A32NX"),
    "A21N": (_A320, "A320neo checklist, not A321-specific"),
    "A339": ("https://simmerdream.com/wp-content/uploads/2022/11/AIRBUS-A330-CHECKLIST.pdf", "A330-900"),
    "A359": (_BAV + "a350/BAV-A35K-CL-3.pdf", "A350-1000 checklist"),
    "B738": ("https://allafricanairways.com/wp-content/uploads/2023/07/B737-800-PMDG-Abbreviated-Check-List-1.3.pdf", "PMDG 737-800"),
    "B748": ("https://www.skyjetvirtual.com/downloads/fleet/docs/b747/B747-NormalChecklist.pdf", "747-8i"),
    "B77W": ("https://flyuk.aero/assets/downloads/resources/checklists/UKV-PRD-B777-CHECKLIST-V2.pdf", "Boeing 777"),
    "B78X": ("https://skyjetvirtual.com/downloads/fleet/docs/b787/B787-NormalChecklist.pdf", "787-8/9 checklist, not -10"),
    "E175": (_BAV + "e-jets/notices/BAV-E190-OMN%20%281-2024%29-Normal%20Checklist.pdf", "E190 checklist"),
}

EMERGENCY_CHECKLIST_PDFS = {
    "C172": (_C172, "172S"),
    "C152": (_C152, ""),
    "C208": (_C208, "208B, abnormal section"),
    "SR22": (_SR22, ""),
    "DA40": (_DA40, "DA40 NG"),
    "BE58": ("https://files.bavirtual.co.uk/bavirtual-docstore/om-b/bavirtual-flying-club/beechcraft-baron-58/Baron%20Non-Normal%20Checklist%20Issue%204.pdf", "Baron BE58, not G58-specific"),
    "A359": (_BAV + "a350/BAV%20A351%20QRH.pdf", "A350-1000 QRH"),
    "B77W": ("https://sf5213ba276ed9719.jimcontent.com/download/version/1501276670/module/6072479013/name/B777%20QRH.pdf", "older 777 QRH"),
}

# Matches sim aircraft titles and typed names to a type code.
AIRCRAFT_PATTERNS = {
    "C172": r"skyhawk|(?<!\d)172(?!\d)",
    "C152": r"(?<!\d)152(?!\d)",
    "C208": r"caravan|(?<!\d)208",
    "C25C": r"cj4|c25c",
    "C700": r"longitude|c700",
    "B350": r"king ?air 350|b350",
    "BE36": r"bonanza|be36",
    "BE58": r"baron|be58",
    "TBM9": r"tbm",
    "PC12": r"pc-?12",
    "SR22": r"sr-?22",
    "DA40": r"da-?40",
    "DA62": r"da-?62",
    "P28A": r"pa-?28(?!r)|p28a|archer|cherokee",
    "A20N": r"a320|a20n",
    "A21N": r"a321|a21n",
    "A339": r"a330|a339",
    "A359": r"a350|a359",
    "B738": r"(?<!\d)737(?!\d)|b738",
    "B748": r"(?<!\d)747(?!\d)|b748",
    "B77W": r"(?<!\d)777(?!\d)|b77w",
    "B78X": r"(?<!\d)787(?!\d)|b78x",
    "AT76": r"\batr\b|at76",
    "E175": r"e-?1[79][05]",
    "DHC6": r"twin otter|dhc-?6",
    "MD82": r"md-?8\d",
}


def aircraft_code(name):
    text = str(name or "").lower()
    return next((code for code, pattern in AIRCRAFT_PATTERNS.items() if re.search(pattern, text)), None)


def local_checklist(code, mode):
    # n_ = normal only, e_ = emergency only, no prefix = both in one file.
    prefix = "e_" if mode == "emergency" else "n_"
    for filename in (prefix + code + ".pdf", code + ".pdf"):
        for base in (APP_DIR, RESOURCE_DIR):
            path = os.path.join(base, "checklists", filename)
            if os.path.isfile(path):
                return path
    return ""


def merc(lat):
    lat = max(-85.05112878, min(85.05112878, lat))
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def haversine_nm(a, b):
    r = 3440.065
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat = lat2 - lat1
    dlon = math.radians((b[1] - a[1] + 180) % 360 - 180)
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def distance_m(a, b):
    return haversine_nm(a, b) * 1852.0


def initial_bearing(a, b):
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlon = math.radians((b[1] - a[1] + 180) % 360 - 180)
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def destination_point(start, bearing_deg, distance_nm):
    radius_nm = 3440.065
    angular = distance_nm / radius_nm
    brg = math.radians(bearing_deg)
    lat1, lon1 = math.radians(start[0]), math.radians(start[1])
    lat2 = math.asin(math.sin(lat1) * math.cos(angular) +
                     math.cos(lat1) * math.sin(angular) * math.cos(brg))
    lon2 = lon1 + math.atan2(math.sin(brg) * math.sin(angular) * math.cos(lat1),
                             math.cos(angular) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180


def crossed(a, b, prev, cur, ext_a=False, ext_b=False):
    def xy(p):
        return math.radians((p[1] - a[1] + 180) % 360 - 180), merc(p[0]) - merc(a[0])

    def cross(u, v):
        return u[0] * v[1] - u[1] * v[0]

    end, p, c = xy(b), xy(prev), xy(cur)
    if (cross(end, p) > 0) == (cross(end, c) > 0):
        return False
    d = (c[0] - p[0], c[1] - p[1])
    t = cross(p, d) / cross(end, d)
    return (ext_a or t >= 0) and (ext_b or t <= 1)


def segment_nm(p, a, b):
    r = 3440.065
    d13, d12 = haversine_nm(a, p), haversine_nm(a, b)
    diff = math.radians(initial_bearing(a, p) - initial_bearing(a, b))
    if d12 < 0.001 or math.cos(diff) <= 0:
        return d13
    xt = math.asin(math.sin(d13 / r) * math.sin(diff))
    along = math.acos(max(-1.0, min(1.0, math.cos(d13 / r) / math.cos(xt)))) * r
    return haversine_nm(b, p) if along > d12 else abs(xt) * r


TRAIL_STOPS = (
    (0, (255, 115, 29)),
    (4000, (245, 196, 24)),
    (10000, (34, 197, 94)),
    (20000, (14, 165, 233)),
    (30000, (99, 102, 241)),
    (40000, (192, 132, 252)),
)


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def rgb_to_hex(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(round(v)))) for v in rgb)


def trail_rgb(alt, on_ground, ground_alt):
    white = (255, 255, 255)
    if on_ground:
        return white
    if alt <= TRAIL_STOPS[0][0]:
        rgb = TRAIL_STOPS[0][1]
    elif alt >= TRAIL_STOPS[-1][0]:
        rgb = TRAIL_STOPS[-1][1]
    else:
        rgb = TRAIL_STOPS[-1][1]
        for (low, a), (high, b) in zip(TRAIL_STOPS, TRAIL_STOPS[1:]):
            if low <= alt <= high:
                span = max(1e-6, high - low)
                t = (alt - low) / span
                t = t * t * (3.0 - 2.0 * t)
                rgb = mix(a, b, t)
                break
    ref_ground = ground_alt if ground_alt is not None else 0.0
    agl = max(0.0, alt - ref_ground)
    if agl < 1500.0:
        blend = agl / 1500.0
        blend = blend * blend * (3.0 - 2.0 * blend)
        rgb = mix(white, rgb, blend)
    return rgb


def normalise_name(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def way_aliases(tags):
    aliases = set()
    for key in ("ref", "name", "local_ref", "alt_name"):
        value = tags.get(key, "")
        if value:
            aliases.add(normalise_name(value))
            match = re.search(r"(?:TAXIWAY|TWY)\s+([A-Z0-9-]+)", value, re.I)
            if match:
                aliases.add(normalise_name(match.group(1)))
            for part in re.split(r"[/,;]", value):
                part = normalise_name(part)
                if part:
                    aliases.add(part)
    return {a for a in aliases if a}


# -----------------------------------------------------------------------------
# Main Application
# -----------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.root.title("MSFS 2024 Flight Assistant")
        self.root.geometry("1420x910")
        self.root.minsize(1050, 700)
        self.root.configure(bg=BG)
        self.root.option_add("*Font", "Tahoma 9")
        try:
            style = ttk.Style(self.root)
            if "classic" in style.theme_names():
                style.theme_use("classic")
        except tk.TclError:
            pass
        self.root.report_callback_exception = self._report_callback_exception

        self.data = None
        self.aircraft_title = ""
        self.facility_client = None
        self.prev = None
        self.plane = None
        self.icons = {}
        self.icon_key = None
        self.low_count = 0
        self.rec = None
        self.drawing = False
        self.points, self.line_markers, self.line_ext, self.line_path = [], [], [], None
        self.plan_fixes, self.plan_marks, self.plan_path = [], [], None
        self.airport_icao = None
        self.airport_ways, self.airport_nodes, self.airport_parking = [], {}, []
        self.airport_paths, self.airport_labels = [], []
        self.taxi_graph = {}
        self.taxi_way_nodes = {}
        self.taxi_alias_nodes = {}
        self.taxi_route_items = []
        self.descent_items = []

        # Weather & TOD overlay state
        self.precip_enabled = tk.BooleanVar(value=False)
        self.tod_items = []
        self.rainviewer_path = None
        self.radar_active = False

        self.settings_path = self._settings_path()
        self.settings = self._load_settings()
        configured_dll = (str(self.settings.get("simconnect_dll_path", "")).strip()
                          if self.settings.get("override_dll") else "")
        self.simconnect_dll_path = discover_simconnect_sdk_dll(configured_dll)
        self.facility_error = None
        self.simconnect_connected = False

        self.endless = tk.BooleanVar(value=False)
        self.fuel_limit = tk.StringVar(value="20")
        self.custom = list(ESC)
        self.offcourse_nm = tk.StringVar(value="5")
        self.corridor, self.was_inside = None, False
        self.tracking = True
        self.trail = []
        self.trail_last = None
        self.trail_last_rgb = None
        self.ground_alt = None
        self.fuel_ready = False
        self._last_fuel_args = None

        chosen = os.path.join(os.path.dirname(self.settings_path), "setup.json")
        if os.path.isfile(chosen):
            try:
                with open(chosen, encoding="utf-8-sig") as h:
                    self.settings.update(json.load(h))
                with open(self.settings_path, "w", encoding="utf-8") as h:
                    json.dump(self.settings, h)
                os.remove(chosen)
            except (OSError, ValueError):
                pass
        if not self.settings.get("tutorial_done"):
            root.after(1500, self.run_tutorial)
        self.theme = self.settings.get("theme") if self.settings.get("theme") in THEMES else "Retro"
        globals().update(THEMES[self.theme])
        self.line_keys, self.record_target, self.route_via = list(ESC), "custom", {}
        self._build_ui()
        self.root.after_idle(lambda: self.set_theme(self.theme))
        self._build_menus()
        self.map.add_left_click_map_command(self.map_click)
        self.root.bind_all("<KeyPress>", self.key_down)
        self.root.bind_all("<KeyRelease>", self.key_up)
        threading.Thread(target=self.read_sim, daemon=True).start()
        self.tick()

    def _label(self, parent, text="", fg=None, font=("Tahoma", 10), **kwargs):
        fg = fg or TEXT
        return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=fg, font=font,
                        anchor="w", justify="left", **kwargs)

    def _button(self, parent, text, command, kind=""):
        btn = tk.Button(parent, text=text, command=command, bg=BG, fg=TEXT,
                        activebackground="#000080", activeforeground="#ffff00",
                        relief="raised", borderwidth=4, cursor="hand2", padx=12, pady=5)
        if kind:
            btn.kind = kind
        return btn

    def _build_ui(self):
        header = tk.Frame(self.root, bg=BG, padx=12, pady=6, relief="raised", borderwidth=3)
        header.pack(side="top", fill="x")
        plate = tk.Frame(header, bg=BG)
        plate.pack(side="top", fill="x")
        self.brand_badge = self._label(plate, "MSFS 2024  /  FLIGHT ASSISTANT", TEXT, ("Courier New", 12, "bold"))
        self.brand_badge.pack(side="left")
        self.header_status = self._label(plate, "CONNECTING TO SIMCONNECT...", MUTED, ("Courier New", 9, "bold"))
        self.header_status.pack(side="right")
        tk.Frame(header, height=4, bg=BG, relief="sunken", bd=2).pack(side="top", fill="x", pady=4)
        keys = tk.Frame(header, bg=BG)
        keys.pack(side="top", fill="x")

        for text, command, kind in (("Clear trail", self.clear_trail, "danger"),
                                    ("ADS-B / FlightAware", self.open_flight_tracker_matcher, ""),
                                    ("Charts", self.open_airport_charts, ""),
                                    ("Checklists", self.open_aircraft_checklists, "")):
            button = self._button(keys, text, command, kind=kind)
            button.pack(side="left", padx=(0, 18 if kind else 6))
            self._hover(button)
        self.precip_chk = tk.Checkbutton(
            keys, text="Precipitation", variable=self.precip_enabled,
            command=self.toggle_precipitation, bg=BG, fg=TEXT,
            selectcolor=FIELD, activebackground=BG, activeforeground=TEXT,
            cursor="hand2"
        )
        self.precip_chk.pack(side="right")

        self.map = tkintermapview.TkinterMapView(self.root, corner_radius=0)
        self.map.pack(side="top", fill="both", expand=True, padx=2, pady=2)
        self.attribution = tk.Label(self.map, text="© OpenStreetMap · RainViewer · OpenSky / FlightAware",
                                    bg=BG, fg=TEXT, font=("Tahoma", 8), relief="raised", bd=2)
        self.attribution.place(relx=1, rely=1, anchor="se")
        self.map.set_tile_server("https://tile.openstreetmap.org/{z}/{x}/{y}.png", max_zoom=19)
        fetch = self.map.request_image_from_server

        def themed_tile(server, zoom, x, y):
            raw = fetch("https://tile.openstreetmap.org/{z}/{x}/{y}.png", zoom, x, y)
            base_img = Image.open(raw).convert("RGB")
            if self.theme == "Dark":
                hsv = ImageOps.invert(base_img).convert("HSV")
                hue, sat, val = hsv.split()
                sat = sat.point(lambda s: min(255, int(s * 0.85)))
                base_img = Image.merge("HSV", (hue.point(lambda h: (h + 128) % 256), sat, val)).convert("RGB")

            if self.radar_active and self.rainviewer_path and zoom <= 12:
                try:
                    radar_url = f"https://tilecache.rainviewer.com{self.rainviewer_path}/256/{zoom}/{x}/{y}/2/1_1.png"
                    req = urllib.request.Request(radar_url, headers={"User-Agent": "MSFS2024FlightAssistant/1.0"})
                    with urllib.request.urlopen(req, timeout=4) as resp:
                        overlay = Image.open(io.BytesIO(resp.read())).convert("RGBA")
                    alpha = overlay.split()[3].point(lambda a: int(a * 0.72))
                    overlay.putalpha(alpha)
                    base_img = Image.alpha_composite(base_img.convert("RGBA"), overlay).convert("RGB")
                except Exception:
                    pass

            out = io.BytesIO()
            base_img.save(out, "PNG")
            out.seek(0)
            return out

        self.map.request_image_from_server = themed_tile
        self.map.set_position(52.57, -0.24)
        self.map.set_zoom(6)

        footer = tk.Frame(self.root, bg=BG, padx=14, pady=6, relief="sunken", borderwidth=3)
        footer.pack(side="bottom", fill="x")
        self.status = self._label(footer, "Waiting for a flight in MSFS 2024...", MUTED,
                                  ("Tahoma", 9))
        self.status.pack(side="left", fill="x", expand=True)
        self.status.configure(cursor="hand2")
        self.status.bind("<Button-1>", self.copy_status_message)
        self.fuel_bar = tk.Canvas(footer, height=16, width=180, bg=FIELD, highlightthickness=0, bd=0)
        self.fuel_bar.pack(side="right", padx=(10, 0), pady=1)
        self.fuel_bar.bind("<Configure>", lambda _e: self._redraw_last_fuel())
        self.fuel_label = self._label(footer, "FUEL", MUTED, ("Tahoma", 8, "bold"))
        self.fuel_label.pack(side="right")

    def _build_menus(self):
        bar = tk.Frame(self.root, bg=BG, relief="raised", bd=2)
        first = self.root.pack_slaves()
        bar.pack(side="top", fill="x", **({"before": first[0]} if first else {}))

        aircraft = tk.Menu(bar, tearoff=False)
        aircraft.add_command(label="Aircraft status & telemetry...", command=self.show_telemetry)
        aircraft.add_command(label="Aircraft normal & emergency checklists...", command=self.open_aircraft_checklists)
        aircraft.add_command(label="Centre map on aircraft", command=self.centre)
        self._cascade(bar, "Aircraft", aircraft)

        metar_menu = tk.Menu(bar, tearoff=False)
        metar_menu.add_command(label="Open Live METAR & TAF Decoder...", command=self.open_metar_decoder)
        self._cascade(bar, "METAR", metar_menu)

        flight = tk.Menu(bar, tearoff=False)
        flight.add_command(label="Load flight plan (.PLN / .TXT / .CSV)...", command=self.load_plan)
        flight.add_command(label="Create / edit text flight plan...", command=self.open_text_plan_editor)
        flight.add_command(label="Paste / copy route text...",
                           command=lambda: self.open_route_box(lambda: self.plan_fixes, self._set_flight_plan))
        flight.add_command(label="Save flight plan as text...", command=self.save_text_plan)
        flight.add_separator()
        flight.add_command(label="Find live / route flight (OpenSky ADS-B & FlightAware)...",
                           command=self.open_flight_tracker_matcher)
        flight.add_command(label="Arrival / Departure Charts (SID/STAR/ILS)...", command=self.open_airport_charts)
        flight.add_separator()
        flight.add_command(label="Clear flight plan", command=self.clear_plan)
        flight.add_command(label="Flight plan waypoints", command=self.show_waypoints)
        self._cascade(bar, "Flight Plan", flight)

        line = tk.Menu(bar, tearoff=False)
        line.add_command(label="Configure line guard...", command=self.open_line_guard)
        line.add_command(label="Draw line (click two map points)", command=self.start_line)
        line.add_command(label="Clear line", command=self.clear_line)
        self._cascade(bar, "Line Guard", line)

        fuel = tk.Menu(bar, tearoff=False)
        fuel.add_command(label="Configure low-fuel assistant...", command=self.open_fuel_assistant)
        fuel.add_command(label="Test fuel key in 3 seconds", command=self.test)
        self._cascade(bar, "Fuel Assistant", fuel)

        taxi = tk.Menu(bar, tearoff=False)
        taxi.add_command(label="Open Taxiway Assistant...", command=self.open_taxiway_assistant)
        taxi.add_command(label="Calculate taxi route", command=self.calculate_taxi_route)
        taxi.add_command(label="Clear taxi route", command=self.clear_taxi_route)
        taxi.add_command(label="Clear airport layout", command=self.clear_airport)
        self._cascade(bar, "Taxiway Assistant", taxi)

        descent = tk.Menu(bar, tearoff=False)
        descent.add_command(label="Open Descent Assistant...", command=self.open_descent_assistant)
        descent.add_command(label="Plot quick 3° TOD marker", command=self.plot_quick_tod)
        descent.add_command(label="Clear descent markers", command=self.clear_descent)
        self._cascade(bar, "Descent Assistant", descent)

        tools = tk.Menu(bar, tearoff=False)
        tools.add_command(label="Crosswind & Headwind Calculator...", command=self.open_crosswind_calc)
        tools.add_command(label="Holding & Fuel Endurance Estimator...", command=self.open_holding_calc)
        self._cascade(bar, "Tools", tools)

        settings = tk.Menu(bar, tearoff=False)
        settings.add_command(label="Application settings...", command=self.open_settings)
        settings.add_command(label="Replay tutorial", command=self.run_tutorial)
        settings.add_separator()
        settings.add_command(label="About / data sources", command=self.about)
        settings.add_command(label="Re-centre map", command=self.centre)
        self._cascade(bar, "Settings", settings)

    def _hover(self, button):
        def leave(_event=None):
            colors = button.__dict__.pop("normal_colors", None)
            if colors:
                button.config(bg=colors[0], fg=colors[1])

        def enter(_event=None):
            if self.theme == "Retro":
                return
            if "normal_colors" not in button.__dict__ and str(button.cget("state")) != "disabled":
                button.normal_colors = (button.cget("bg"), button.cget("fg"))

        button.bind("<Enter>", enter)
        button.bind("<Leave>", leave)
        return leave

    def _cascade(self, bar, label, menu):
        button = tk.Button(bar, text=label, bg=BG, fg=TEXT, activebackground="#000080",
                           activeforeground="#ffff00", relief="raised", bd=2, padx=9, pady=3)
        button.pack(side="left", padx=1, pady=1)
        button.kind = "menu"
        leave = self._hover(button)

        def open_menu():
            try:
                menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
            finally:
                menu.grab_release()
                leave()

        button.config(command=open_menu)

    # -------------------------------------------------------------------------
    # Auto Find Nearest Airport (Taxiway Assistant only)
    # -------------------------------------------------------------------------
    def _reference_position(self):
        pos = self.live_position()
        if pos:
            return pos
        try:
            return tuple(self.map.get_position())
        except Exception:
            return (51.47, -0.45)

    def auto_find_nearest_airport(self, target_var=None, auto_load=True):
        ref = self._reference_position()
        self.status.config(text=f"Scanning for nearest airport to {ref[0]:.3f}, {ref[1]:.3f}...")

        def worker():
            icao, dist_nm = None, None
            try:
                query = (
                    f'[out:json][timeout:6];'
                    f'node["aeroway"="aerodrome"]["icao"](around:120000,{ref[0]},{ref[1]});'
                    f'out 12;'
                )
                url = "https://overpass-api.de/api/interpreter?data=" + urllib.parse.quote(query)
                payload = http_get_json(url, timeout=7)
                best = None
                for el in payload.get("elements", []):
                    code = str(el.get("tags", {}).get("icao", "")).strip().upper()
                    if ICAO_RE.fullmatch(code):
                        d = haversine_nm(ref, (el["lat"], el["lon"]))
                        if best is None or d < best[1]:
                            best = (code, d)
                if best:
                    icao, dist_nm = best
            except Exception:
                pass

            if not icao:
                best_code, best_lat, best_lon = min(
                    KNOWN_AIRPORTS, key=lambda a: haversine_nm(ref, (a[1], a[2]))
                )
                icao = best_code
                dist_nm = haversine_nm(ref, (best_lat, best_lon))

            def finish():
                if target_var is not None:
                    target_var.set(icao)
                if hasattr(self, "airport_code_var"):
                    try:
                        self.airport_code_var.set(icao)
                    except tk.TclError:
                        pass
                self.status.config(text=f"Nearest airport detected: {icao} ({dist_nm:.1f} NM away).")
                if auto_load and self.facility_client is not None:
                    self.load_airport(icao)

            self.root.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------------------
    # Precipitation Radar Toggle
    # -------------------------------------------------------------------------
    def _reload_map_tiles(self):
        self.map.set_tile_server("https://tile.openstreetmap.org/{z}/{x}/{y}.png", max_zoom=19)

    def toggle_precipitation(self):
        if not self.precip_enabled.get():
            was_radar = self.radar_active
            self.radar_active = False
            if was_radar:
                self._reload_map_tiles()
            self.status.config(text="Precipitation radar off.")
            return

        self.status.config(text="Loading live RainViewer precipitation radar over map...")

        def worker():
            try:
                data = http_get_json("https://api.rainviewer.com/public/weather-maps.json", timeout=7)
                frames = data.get("radar", {}).get("past", [])
                if not frames:
                    raise ValueError("No radar frames available.")
                self.rainviewer_path = frames[-1]["path"]
                self.radar_active = True
                self.root.after(0, lambda: (
                    self._reload_map_tiles(),
                    self.status.config(text="Live precipitation radar active (RainViewer)."),
                ))
            except Exception as exc:
                self.radar_active = False
                self.precip_enabled.set(False)
                self.root.after(0, lambda e=str(exc): self.status.config(
                    text=f"Precipitation radar unavailable: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------------------
    # Aircraft Normal & Emergency Checklists (Auto-detect + Search)
    # -------------------------------------------------------------------------
    def _clean_aircraft_query(self, title):
        q = str(title or "").strip()
        for noise in ("MSFS", "Asobo", "2024", "2020", "Livery", "Default", "G1000"):
            q = re.sub(rf"\b{noise}\b", "", q, flags=re.I)
        q = re.sub(r"\s+", " ", q).strip(" -_")
        return q

    def _open_checklist_search(self, aircraft_name, mode="normal"):
        name = str(aircraft_name or "").strip()
        if not name:
            return
        if mode == "flightsim":
            webbrowser.open("https://flightsim.to/others/checklists?search=" + urllib.parse.quote(name))
            self.status.config(text=f"Searched Flightsim.to for {name}.")
            return
        links = EMERGENCY_CHECKLIST_PDFS if mode == "emergency" else NORMAL_CHECKLIST_PDFS
        code = aircraft_code(name)
        path = local_checklist(code, mode) if code else ""
        if path:
            os.startfile(path)
            self.status.config(text=f"Opened {os.path.basename(path)} for {name}.")
            return
        entry = links.get(code)
        if not entry:
            message = f"No {mode} checklist PDF for {name} yet."
            if code:
                prefix = "e_" if mode == "emergency" else "n_"
                message += f" Add {prefix}{code}.pdf or {code}.pdf to the checklists folder."
            self.status.config(text=message)
            messagebox.showinfo("Checklists", message)
            return
        url, note = entry
        webbrowser.open(url)
        self.status.config(text=f"Opened {mode} checklist PDF for {name}" + (f" ({note})." if note else "."))

    def open_aircraft_checklists(self):
        detected = self._clean_aircraft_query(getattr(self, "aircraft_title", ""))
        win = self._dialog("Aircraft Normal & Emergency Checklists", "640x560")

        top = self._section(win, "Detected MSFS 2024 Aircraft")
        if detected:
            self._label(top, f"Detected aircraft: {detected}", TEXT, ("Courier New", 10, "bold")).pack(fill="x", pady=(0, 6))
            drow = tk.Frame(top, bg=CARD)
            drow.pack(fill="x")
            self._button(drow, "Normal Checklists",
                         lambda: self._open_checklist_search(detected, "normal"), kind="primary").pack(side="left", padx=(0, 6))
            self._button(drow, "Emergency Checklists",
                         lambda: self._open_checklist_search(detected, "emergency"), kind="danger").pack(side="left", padx=(0, 6))
            self._button(drow, "Flightsim.to",
                         lambda: self._open_checklist_search(detected, "flightsim")).pack(side="left")
        else:
            self._label(top, "No active aircraft detected from SimConnect. Search and select an aircraft below.",
                        MUTED).pack(fill="x")

        search_sec = self._section(win, "Search or Choose Aircraft")
        search_var = tk.StringVar(value=detected)
        srow = tk.Frame(search_sec, bg=CARD)
        srow.pack(fill="x", pady=(0, 6))
        self._label(srow, "Aircraft:", MUTED).pack(side="left")
        entry = tk.Entry(srow, textvariable=search_var, bg=FIELD, fg=TEXT, font=("Consolas", 11))
        entry.pack(side="left", fill="x", expand=True, padx=8, ipady=3)

        listbox = tk.Listbox(search_sec, height=9, bg=FIELD, fg=TEXT, font=("Consolas", 10))
        listbox.pack(fill="both", expand=True, pady=(0, 8))

        filtered = []

        def refresh_list(*_args):
            needle = search_var.get().strip().lower()
            listbox.delete(0, "end")
            filtered.clear()
            for label, code in COMMON_AIRCRAFT_CHECKLISTS:
                if not needle or needle in label.lower() or needle in code.lower():
                    filtered.append((label, code))
                    listbox.insert("end", f"{label}  [{code}]")
            if filtered:
                listbox.selection_set(0)

        search_var.trace_add("write", refresh_list)
        refresh_list()

        def chosen_name():
            sel = listbox.curselection()
            if sel and 0 <= sel[0] < len(filtered):
                return filtered[sel[0]][0]
            return search_var.get().strip()

        def on_pick(_event=None):
            name = chosen_name()
            if name:
                search_var.set(name)

        listbox.bind("<Double-Button-1>", lambda _e: self._open_checklist_search(chosen_name(), "normal"))
        listbox.bind("<<ListboxSelect>>", on_pick)

        brow = tk.Frame(search_sec, bg=CARD)
        brow.pack(fill="x")
        self._button(brow, "Normal Checklists",
                     lambda: self._open_checklist_search(chosen_name(), "normal"), kind="primary").pack(side="left", padx=(0, 6))
        self._button(brow, "Emergency Checklists",
                     lambda: self._open_checklist_search(chosen_name(), "emergency"), kind="danger").pack(side="left", padx=(0, 6))
        self._button(brow, "Flightsim.to",
                     lambda: self._open_checklist_search(chosen_name(), "flightsim")).pack(side="left")

    # -------------------------------------------------------------------------
    # OpenSky ADS-B + FlightAware / ADS-B Exchange Route Matcher
    # -------------------------------------------------------------------------
    def _plan_endpoints(self):
        dep = arr = ""
        if self.plan_fixes:
            first = self._fix_parts(self.plan_fixes[0])[0].upper()
            last = self._fix_parts(self.plan_fixes[-1])[0].upper()
            if ICAO_RE.fullmatch(first):
                dep = first
            if ICAO_RE.fullmatch(last):
                arr = last
        if not dep and self.airport_icao:
            dep = self.airport_icao
        return dep, arr

    def open_flight_tracker_matcher(self):
        dep_default, arr_default = self._plan_endpoints()
        win = self._dialog("Live ADS-B & FlightAware Route Lookup", "600x450")
        f = self._section(win, "Route Search (Origin & Destination)")
        row = tk.Frame(f, bg=CARD)
        row.pack(fill="x", pady=4)
        dep_var = tk.StringVar(value=dep_default)
        arr_var = tk.StringVar(value=arr_default)
        self._label(row, "Departure ICAO:", MUTED).pack(side="left")
        tk.Entry(row, textvariable=dep_var, width=8, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left", padx=(6, 16))
        self._label(row, "Arrival ICAO:", MUTED).pack(side="left")
        tk.Entry(row, textvariable=arr_var, width=8, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left", padx=6)

        out = self._section(win, "ADS-B / Tracker Result")
        result_box = tk.Text(out, height=9, wrap="word", font=("Consolas", 10), bg=FIELD, fg=TEXT)
        result_box.pack(fill="both", expand=True)
        result_box.insert("1.0", "Search live ADS-B traffic (OpenSky) near departure/arrival or open FlightAware / ADS-B Exchange.")

        def search():
            dep = dep_var.get().strip().upper()
            arr = arr_var.get().strip().upper()
            if not (ICAO_RE.fullmatch(dep) and ICAO_RE.fullmatch(arr)):
                result_box.delete("1.0", "end")
                result_box.insert("1.0", "Enter valid 4-character Departure and Arrival ICAO codes.")
                return
            result_box.delete("1.0", "end")
            result_box.insert("1.0", f"Checking live ADS-B traffic for {dep} -> {arr} (OpenSky Network)...")

            def worker():
                fa_url = f"https://www.flightaware.com/live/findflight?origin={dep}&destination={arr}"
                matches = []
                try:
                    arr_pt = next(((lat, lon) for code, lat, lon in KNOWN_AIRPORTS if code == arr), None)
                    states_url = "https://opensky-network.org/api/states/all"
                    if arr_pt:
                        states_url += (
                            f"?lamin={arr_pt[0] - 4.0:.2f}&lamax={arr_pt[0] + 4.0:.2f}"
                            f"&lomin={arr_pt[1] - 5.0:.2f}&lomax={arr_pt[1] + 5.0:.2f}"
                        )
                    payload = http_get_json(states_url, timeout=9)
                    for st in payload.get("states", []) or []:
                        if len(st) < 11 or st[5] is None or st[6] is None:
                            continue
                        cs = str(st[1] or "").strip()
                        country = str(st[2] or "").strip()
                        alt_m = st[7]
                        gs_mps = st[9]
                        if cs:
                            alt_ft = int(round(alt_m * 3.28084)) if alt_m is not None else 0
                            gs_kt = int(round(gs_mps * 1.94384)) if gs_mps is not None else 0
                            matches.append((cs, country, alt_ft, gs_kt))
                except Exception:
                    pass

                def show():
                    result_box.delete("1.0", "end")
                    if matches:
                        top = matches[:6]
                        lines = [
                            f"ROUTE: {dep} -> {arr}",
                            f"LIVE ADS-B AIRCRAFT NEAR {arr} ({len(matches)} seen on OpenSky):",
                            "",
                        ]
                        for cs, country, alt_ft, gs_kt in top:
                            lines.append(f"• {cs:<9}  {alt_ft:>6,} ft   {gs_kt:>3} kt   ({country})")
                        lines.append("")
                        lines.append(f"FlightAware route search: {fa_url}")
                        result_box.insert("1.0", "\n".join(lines))
                    else:
                        result_box.insert(
                            "1.0",
                            f"ROUTE: {dep} -> {arr}\n"
                            "No live OpenSky state vectors returned in that window.\n"
                            f"Opening FlightAware route finder:\n{fa_url}"
                        )
                        webbrowser.open(fa_url)

                self.root.after(0, show)

            threading.Thread(target=worker, daemon=True).start()

        btn_row = tk.Frame(f, bg=CARD)
        btn_row.pack(fill="x", pady=(6, 0))
        self._button(btn_row, "Check Live ADS-B", search, kind="primary").pack(side="left", padx=(0, 6))
        self._button(btn_row, "Open FlightAware Route",
                     lambda: webbrowser.open(f"https://www.flightaware.com/live/findflight?origin={dep_var.get().strip().upper()}&destination={arr_var.get().strip().upper()}")).pack(side="left", padx=(0, 6))
        self._button(btn_row, "Open ADS-B Exchange",
                     lambda: webbrowser.open("https://globe.adsbexchange.com/")).pack(side="left")

    # -------------------------------------------------------------------------
    # Arrival / Departure Charts (SID / STAR / ILS)
    # -------------------------------------------------------------------------
    def open_airport_charts(self):
        dep_default, arr_default = self._plan_endpoints()
        win = self._dialog("Arrival & Departure Charts (SID / STAR / ILS)", "560x390")
        f = self._section(win, "Select Airport from Flight Plan or Enter ICAO")
        icao_var = tk.StringVar(value=arr_default or dep_default or self.airport_icao or "EGLL")
        row = tk.Frame(f, bg=CARD)
        row.pack(fill="x", pady=4)
        self._label(row, "Airport ICAO:", MUTED).pack(side="left")
        tk.Entry(row, textvariable=icao_var, width=10, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left", padx=8)
        if dep_default:
            self._button(row, f"DEP: {dep_default}", lambda: icao_var.set(dep_default)).pack(side="left", padx=3)
        if arr_default:
            self._button(row, f"ARR: {arr_default}", lambda: icao_var.set(arr_default)).pack(side="left", padx=3)

        links = self._section(win, "Open Official Chart Plates")
        self._button(links, "Open ChartFox (SID / STAR / ILS / Taxi Charts)",
                     lambda: webbrowser.open(f"https://chartfox.org/{icao_var.get().strip().upper()}"),
                     kind="primary").pack(fill="x", pady=3)
        self._button(links, "Open AirNav Airport Diagrams & Approaches (US)",
                     lambda: webbrowser.open(f"https://www.airnav.com/airport/{icao_var.get().strip().upper()}")).pack(fill="x", pady=3)
        self._button(links, "Open SkyVector Airport Information & Charts",
                     lambda: webbrowser.open(f"https://skyvector.com/airport/{icao_var.get().strip().upper()}")).pack(fill="x", pady=3)
        self._button(links, "Open FlightAware Airport Instrument Procedures",
                     lambda: webbrowser.open(f"https://www.flightaware.com/resources/airport/{icao_var.get().strip().upper()}/procedures")).pack(fill="x", pady=3)

    # -------------------------------------------------------------------------
    # Dedicated METAR Tab, Crosswind, Holding, TOD
    # -------------------------------------------------------------------------
    def open_metar_decoder(self):
        dep_default, _ = self._plan_endpoints()
        win = self._dialog("Live METAR & TAF Decoder", "620x460")
        f = self._section(win, "Airport Weather")
        icao_var = tk.StringVar(value=dep_default or self.airport_icao or "EGLL")
        row = tk.Frame(f, bg=CARD)
        row.pack(fill="x", pady=4)
        tk.Entry(row, textvariable=icao_var, width=10, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left", padx=(0, 8))
        out = tk.Text(win, height=16, wrap="word", font=("Consolas", 10), bg=FIELD, fg=TEXT)
        out.pack(fill="both", expand=True, padx=12, pady=8)

        def fetch():
            icao = icao_var.get().strip().upper()
            out.delete("1.0", "end")
            out.insert("1.0", f"Fetching live METAR/TAF for {icao}...")

            def worker():
                try:
                    url = f"https://aviationweather.gov/api/data/metar?ids={icao}&format=json&taf=true"
                    data = http_get_json(url, timeout=8)
                    if not data:
                        raise ValueError("No METAR returned for that ICAO.")
                    m = data[0]
                    raw = m.get("rawOb", "n/a")
                    flt_cat = m.get("fltCat", "n/a")
                    wdir = m.get("wdir", "VRB")
                    wspd = m.get("wspd", 0)
                    temp = m.get("temp", "n/a")
                    dewp = m.get("dewp", "n/a")
                    altim = m.get("altim", "n/a")
                    visib = m.get("visib", "n/a")
                    text = (
                        f"=== {icao}  [{flt_cat}] ===\n"
                        f"RAW METAR: {raw}\n\n"
                        f"Wind:        {wdir}° at {wspd} kt\n"
                        f"Visibility:  {visib} SM\n"
                        f"Temp / Dew:  {temp}°C / {dewp}°C\n"
                        f"Altimeter:   {altim} hPa\n"
                    )
                except Exception as exc:
                    text = f"Error fetching METAR: {exc}"
                self.root.after(0, lambda: (out.delete("1.0", "end"), out.insert("1.0", text)))

            threading.Thread(target=worker, daemon=True).start()

        self._button(row, "Fetch METAR", fetch, kind="primary").pack(side="left")
        fetch()

    def open_crosswind_calc(self):
        win = self._dialog("Crosswind & Headwind Calculator", "460x340")
        f = self._section(win, "Inputs")
        rwy_var = tk.StringVar(value="270")
        wdir_var = tk.StringVar(value="310")
        wspd_var = tk.StringVar(value="18")
        for label, var in (("Runway Heading (°):", rwy_var), ("Wind Direction (°):", wdir_var), ("Wind Speed (kt):", wspd_var)):
            r = tk.Frame(f, bg=CARD)
            r.pack(fill="x", pady=3)
            self._label(r, label, MUTED, width=22).pack(side="left")
            tk.Entry(r, textvariable=var, width=10, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left")
        res_lbl = self._label(f, "", TEXT, ("Consolas", 10, "bold"))
        res_lbl.pack(fill="x", pady=10)

        def calc():
            try:
                angle = math.radians(float(wdir_var.get()) - float(rwy_var.get()))
                spd = float(wspd_var.get())
                hw = spd * math.cos(angle)
                xw = spd * math.sin(angle)
                side = "RIGHT" if xw > 0 else "LEFT"
                hw_lbl = "HEADWIND" if hw >= 0 else "TAILWIND"
                res_lbl.config(text=f"{hw_lbl}: {abs(hw):.1f} kt\nCROSSWIND: {abs(xw):.1f} kt from {side}")
            except ValueError:
                res_lbl.config(text="Enter valid numeric values.")

        self._button(f, "Calculate", calc, kind="primary").pack(fill="x")
        calc()

    def open_holding_calc(self):
        win = self._dialog("Holding & Fuel Endurance Estimator", "460x340")
        f = self._section(win, "Fuel Endurance")
        fuel_var = tk.StringVar(value="2400")
        burn_var = tk.StringVar(value="1200")
        res_var = tk.StringVar(value="45")
        for label, var in (("Usable Fuel (kg/lb/gal):", fuel_var), ("Fuel Burn Rate (/hr):", burn_var), ("Final Reserve (min):", res_var)):
            r = tk.Frame(f, bg=CARD)
            r.pack(fill="x", pady=3)
            self._label(r, label, MUTED, width=24).pack(side="left")
            tk.Entry(r, textvariable=var, width=10, bg=FIELD, fg=TEXT, font=("Consolas", 11)).pack(side="left")
        out = self._label(f, "", TEXT, ("Consolas", 10, "bold"))
        out.pack(fill="x", pady=10)

        def calc():
            try:
                total_min = (float(fuel_var.get()) / float(burn_var.get())) * 60.0
                avail_min = max(0.0, total_min - float(res_var.get()))
                out.config(text=f"Total Endurance: {int(total_min // 60)}h {int(total_min % 60):02d}m\n"
                                f"Safe Holding Time: {int(avail_min // 60)}h {int(avail_min % 60):02d}m")
            except (ValueError, ZeroDivisionError):
                out.config(text="Enter valid positive values.")

        self._button(f, "Calculate Endurance", calc, kind="primary").pack(fill="x")
        calc()

    def plot_quick_tod(self):
        if not self.data:
            self.status.config(text="Live SimConnect telemetry required for quick TOD marker.")
            return
        lat, lon, _, _, hdg_rad, alt_ft, gs_kt, _ = self.data[:8]
        tod_nm = max(5.0, (alt_ft / 1000.0) * 3.0)
        brg = math.degrees(hdg_rad) % 360.0
        tod_pt = destination_point((lat, lon), brg, tod_nm)
        self.tod_items.append(self.map.set_marker(*tod_pt, text=f"3° TOD ({tod_nm:.1f} NM)",
                                                  text_color=AMBER, marker_color_circle=AMBER, marker_color_outside=AMBER))
        self.tod_items.append(self.map.set_path([(lat, lon), tod_pt], color=AMBER, width=3))
        self.status.config(text=f"Plotted 3:1 Top of Descent marker {tod_nm:.1f} NM ahead.")

    # -------------------------------------------------------------------------
    # Settings, SimConnect, and Ultra-Retro Tacky Button Engine
    # -------------------------------------------------------------------------
    def run_tutorial(self):
        """Step-by-step tour: press the framed button, or Next."""
        steps = [(None, "Welcome aboard. This short tour shows the main controls."),
                 ("Clear trail", "Press Clear trail to wipe the old track and start a new flight."),
                 ("Checklists", "Press Checklists to see normal and emergency PDFs."),
                 ("Line Guard", "Line Guard draws a line that presses Escape when you cross it."),
                 ("Fuel Assistant", "Fuel Assistant presses a key when fuel runs low."),
                 ("Settings", "Change theme or replay this tour from Settings. Happy flying!")]
        win = tk.Toplevel(self.root, bg=CARD, bd=5, relief="raised")
        win.title("Tutorial")
        win.transient(self.root)
        win.attributes("-topmost", True)
        text = tk.Label(win, bg=CARD, fg=TEXT, font=("Courier New", 11, "bold"), wraplength=330, width=36, height=4)
        text.pack(padx=14, pady=10)
        marks = [tk.Frame(self.root, bg="#ff0000") for _ in range(4)]
        state = {"i": 0, "target": None}

        def find(widget, label):
            if isinstance(widget, tk.Button) and widget.cget("text") == label:
                return widget
            return next((f for c in widget.winfo_children() if (f := find(c, label))), None)

        def finish():
            for m in marks:
                m.destroy()
            state["target"] = None
            win.destroy()
            self.settings["tutorial_done"] = True
            self._save_settings()

        def show():
            label, message = steps[state["i"]]
            text.config(text=f"{state['i'] + 1}/{len(steps)}\n{message}")
            state["target"] = b = find(self.root, label) if label else None
            for m in marks:
                m.place_forget()
            if b:
                self.root.update_idletasks()
                x, y = b.winfo_rootx() - self.root.winfo_rootx(), b.winfo_rooty() - self.root.winfo_rooty()
                w, h = b.winfo_width(), b.winfo_height()
                for m, (px, py, pw, ph) in zip(marks, ((x-4, y-4, w+8, 4), (x-4, y+h, w+8, 4),
                                                       (x-4, y, 4, h), (x+w, y, 4, h))):
                    m.place(x=px, y=py, width=pw, height=ph)
                    m.lift()

        def advance():
            if state["i"] == len(steps) - 1:
                return finish()
            state["i"] += 1
            show()

        def clicked(event):
            if win.winfo_exists() and event.widget is state["target"]:
                self.root.after(250, advance)

        row = tk.Frame(win, bg=CARD)
        row.pack(pady=(0, 10))
        for label, cmd in (("Next", advance), ("Skip", finish)):
            tk.Button(row, text=label, command=cmd, width=8, bd=4).pack(side="left", padx=6)
        win.protocol("WM_DELETE_WINDOW", finish)
        self.root.bind_all("<ButtonRelease-1>", clicked, add="+")
        win.geometry(f"+{self.root.winfo_rootx() + 60}+{self.root.winfo_rooty() + 170}")
        show()

    def _settings_path(self):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        folder = os.path.join(base, "MSFS2024FlightAssistant")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "settings.json")

    def _load_settings(self):
        try:
            with open(self.settings_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _save_settings(self):
        try:
            os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
            with open(self.settings_path, "w", encoding="utf-8") as handle:
                json.dump(self.settings, handle, indent=2)
            return True
        except OSError as exc:
            self.status.config(text=f"Settings could not be saved: {exc}")
            return False

    def open_settings(self):
        win = self._dialog("Application Settings", "650x600")
        look = self._section(win, "Theme")
        theme_var = tk.StringVar(value=self.theme)

        def choose_theme():
            self.set_theme(theme_var.get())
            self.settings["theme"] = self.theme
            self._save_settings()

        for name in THEMES:
            tk.Radiobutton(look, text=name, value=name, variable=theme_var, command=choose_theme,
                           bg=CARD, activebackground=CARD).pack(side="left", padx=10)

        sim_section = self._section(win, "MSFS 2024 airport / waypoint data")
        self._label(sim_section, "By default the app uses the SimConnect.dll in the same folder as the app.",
                    MUTED, wraplength=590).pack(fill="x", pady=(0, 7))
        override_var = tk.BooleanVar(value=bool(self.settings.get("override_dll")))
        dll_var = tk.StringVar(value=str(self.settings.get("simconnect_dll_path", "")))
        dll_row = tk.Frame(sim_section, bg=CARD)

        def browse_dll():
            chosen = filedialog.askopenfilename(
                parent=win, title="Select SimConnect.dll",
                filetypes=[("DLL files", "*.dll"), ("All files", "*.*")])
            if chosen:
                dll_var.set(chosen)

        dll_entry = tk.Entry(dll_row, textvariable=dll_var, bg=FIELD, fg=TEXT, relief="sunken", bd=2)
        browse = self._button(dll_row, "Browse...", browse_dll)

        def sync():
            state = "normal" if override_var.get() else "disabled"
            dll_entry.config(state=state)
            browse.config(state=state)

        self._check(sim_section, "Override SimConnect.dll", override_var, sync)
        dll_row.pack(fill="x", pady=4)
        browse.pack(side="right", padx=(6, 0))
        dll_entry.pack(side="left", fill="x", expand=True, ipady=4)
        sync()
        self._label(sim_section, "In use: " + (self.simconnect_dll_path or "built-in basic DLL (no airport data)"),
                    MUTED, wraplength=590).pack(fill="x", pady=(6, 0))

        def save_all_settings():
            path = dll_var.get().strip().strip('"')
            if override_var.get() and not os.path.isfile(path):
                self.status.config(text="A valid SimConnect.dll path is Required!")
                return
            self.settings["override_dll"] = override_var.get()
            self.settings["simconnect_dll_path"] = path
            if self._save_settings():
                self.status.config(text="Settings saved. Restart the app to switch DLL.")
                win.destroy()

        self._button(sim_section, "Save settings", save_all_settings, kind="primary").pack(fill="x", pady=(10, 2))

    def copy_status_message(self, event=None):
        try:
            widget = getattr(event, "widget", None) if event is not None else self.status
            if widget is None:
                widget = self.status
            message = widget.cget("text")
            if not message:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(message)
            self.root.update_idletasks()
        except tk.TclError:
            pass

    def _report_callback_exception(self, exc_type, exc_value, exc_traceback):
        import traceback
        traceback.print_exception(exc_type, exc_value, exc_traceback)
        try:
            if hasattr(self, "status") and self.status.winfo_exists():
                self.status.config(text=f"An error occurred: {exc_value}. Details written to the console.")
        except tk.TclError:
            pass

    def read_sim(self):
        names = ("PLANE_LATITUDE", "PLANE_LONGITUDE", "FUEL_TOTAL_QUANTITY", "FUEL_TOTAL_CAPACITY",
                 "PLANE_HEADING_DEGREES_TRUE", "PLANE_ALTITUDE", "GROUND_VELOCITY", "VERTICAL_SPEED", "SIM_ON_GROUND")
        while True:
            sm = None
            facility_client = None
            try:
                if self.simconnect_dll_path:
                    sm = SimConnect(library_path=self.simconnect_dll_path)
                else:
                    sm = SimConnect()
                self.simconnect_connected = True
                aq = AircraftRequests(sm, _time=200)
                try:
                    facility_client = SimConnectFacilityClient(sm)
                    self.facility_client = facility_client
                    self.facility_error = None
                except Exception as facility_error:
                    self.facility_client = None
                    self.facility_error = str(facility_error)
                while not sm.quit:
                    values = [aq.get(name) for name in names]
                    self.data = None if any(value is None for value in values) else values
                    try:
                        raw_title = aq.get("TITLE")
                        if isinstance(raw_title, bytes):
                            raw_title = raw_title.decode("utf-8", errors="ignore")
                        self.aircraft_title = str(raw_title or "").strip("\x00 ").strip()
                    except Exception:
                        self.aircraft_title = ""
                    time.sleep(0.25)
            except Exception as exc:
                self.simconnect_connected = False
                self.facility_error = f"SimConnect connection failed: {exc}"
            self.data = None
            self.aircraft_title = ""
            self.simconnect_connected = False
            if self.facility_client is facility_client:
                self.facility_client = None
            try:
                if sm:
                    sm.exit()
            except Exception:
                pass
            time.sleep(3)

    def plane_icon(self, heading_deg):
        key = int(round(heading_deg / 5) * 5) % 360
        if key not in self.icons:
            img = Image.new("RGBA", (192, 192))
            pts = [(x * 3, y * 3) for x, y in PLANE]
            shadow = Image.new("RGBA", (192, 192))
            ImageDraw.Draw(shadow).polygon([(x + 4, y + 7) for x, y in pts], fill=(0, 0, 0, 95))
            img = Image.alpha_composite(img, shadow)
            draw = ImageDraw.Draw(img)
            draw.polygon(pts, fill="#facc15")
            draw.line(pts + pts[:2], fill="#0f172a", width=7, joint="curve")
            img = img.rotate(-key, resample=Image.BICUBIC).resize((46, 46), Image.LANCZOS)
            self.icons[key] = ImageTk.PhotoImage(img)
        return self.icons[key]

    def dot(self, color):
        key = "dot_" + color
        if key not in self.icons:
            img = Image.new("RGBA", (48, 48))
            ImageDraw.Draw(img).ellipse((4, 4, 44, 44), fill=color, outline="white", width=6)
            self.icons[key] = ImageTk.PhotoImage(img.resize((14, 14), Image.LANCZOS))
        return self.icons[key]

    def _redraw_last_fuel(self):
        if self._last_fuel_args is not None:
            self._draw_fuel(*self._last_fuel_args)

    def _draw_fuel(self, fuel_pct, limit):
        self._last_fuel_args = (fuel_pct, limit)
        bar = self.fuel_bar
        bar.delete("all")
        if fuel_pct is None:
            return
        width = max(12, bar.winfo_width())
        height = max(8, bar.winfo_height())
        share = max(0.0, min(float(fuel_pct), 100.0)) / 100.0
        is_low = limit is not None and fuel_pct <= limit
        look = MODERN.get(self.theme)

        if look:
            bar.config(bg=BG)
            c1 = look["fuel_low"] if is_low else look["fuel_ok"]
            c2 = look["fuel_low2"] if is_low else look["fuel_ok2"]
            scale = 3
            sw, sh = width * scale, height * scale
            r = sh / 2.0
            track_img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            ImageDraw.Draw(track_img).rounded_rectangle(
                (0, 0, sw - 1, sh - 1), radius=r,
                fill=look["pill_bg"], outline=look["pill_border"], width=scale
            )
            if share > 0.002:
                fill_w = min(sw, max(sh, int(round(sw * share))))
                rgb1 = tuple(int(c1[i:i + 2], 16) for i in (1, 3, 5))
                rgb2 = tuple(int(c2[i:i + 2], 16) for i in (1, 3, 5))
                grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
                gdraw = ImageDraw.Draw(grad)
                for x in range(0, fill_w, 2):
                    t = x / max(1, sw - 1)
                    col = tuple(int(a + (b - a) * t) for a, b in zip(rgb1, rgb2)) + (255,)
                    gdraw.line([(x, 0), (x, sh - 1)], fill=col, width=2)
                mask = Image.new("L", (sw, sh), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, fill_w - 1, sh - 1), radius=r, fill=255)
                track_img.paste(grad, (0, 0), mask)
            pill = ImageTk.PhotoImage(track_img.resize((width, height), Image.LANCZOS))
            self.images["fuel_pill"] = pill
            bar.create_image(0, 0, anchor="nw", image=pill)
        else:
            bar.config(bg="#c8c4b4")
            segs = 18
            lit = int(round(segs * share))
            sw = (width - 4) / segs
            for i in range(segs):
                x0 = 2 + i * sw
                x1 = x0 + sw - 2
                col = "#b6b2a2" if i >= lit else ("#ff0000" if is_low or i < 3 else "#00cc00")
                bar.create_rectangle(x0, 2, x1, height - 2, fill=col, width=0)

    def _retro_button_image(self, width, height, base, kind, pressed=False, hot=False):
        """Physical keycap: metal bezel, screws, dark well, domed cap and lamp."""
        key = ("retro_key", width, height, base, kind, pressed, hot)
        if key not in self.images:
            s = 3
            W, H = width * s, height * s
            img = Image.new("RGB", (W, H), base)
            d = ImageDraw.Draw(img)

            def plate(box, top, bottom, radius, edge="#1a1a16"):
                size = (box[2] - box[0], box[3] - box[1])
                fill = Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top),
                                       Image.linear_gradient("L").resize(size))
                mask = Image.new("L", size, 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
                img.paste(fill, box[:2], mask)
                d.rounded_rectangle((box[0], box[1], box[2] - 1, box[3] - 1), radius, outline=edge, width=2)

            small = kind == "menu"
            rim = 6 if small else 12
            plate((0, 0, W, H), "#f4f1e6", "#77736a", 15)          # bezel
            plate((rim - 3, rim - 3, W - rim + 3, H - rim + 3), "#14140f", "#4a473f", 11)  # well
            top, bottom = {"primary": ("#7dff9e", "#0f8a3a"), "danger": ("#ff7a66", "#a30f0f")}.get(
                kind, ("#fffdf2", "#b9b29c"))
            drop = 8 if pressed else 0
            depth = 2 if pressed else 9
            plate((rim, rim + drop, W - rim, H - rim), "#5a564b", "#2b2923", 9)            # side wall
            face = (rim, rim + drop, W - rim, H - rim - depth)
            plate(face, bottom if pressed else top, top if pressed else bottom, 9)
            plate((face[0] + 5, face[1] + 4, face[2] - 5, face[3] - 4),
                  bottom if pressed else "#ffffff" if hot else top, bottom if not hot else top, 7, edge=bottom)
            if not small:
                for x in (6, W - 7):                                # slotted screws
                    for y in (7, H - 8):
                        d.ellipse((x - 5, y - 5, x + 5, y + 5), fill="#c9c6bb", outline="#22221d", width=2)
                        d.line((x - 3, y + 3, x + 3, y - 3), fill="#22221d", width=2)
                if width > 64:                                      # indicator lamp
                    x, y = rim + 27, (face[1] + face[3]) // 2
                    lit = hot or pressed
                    d.ellipse((x - 13, y - 13, x + 13, y + 13), fill="#8d897d", outline="#111111", width=3)
                    d.ellipse((x - 8, y - 8, x + 8, y + 8), fill="#ffcc00" if lit else "#6b4a00")
                    d.ellipse((x - 5, y - 5, x - 1, y - 1), fill="#ffffff" if lit else "#c9a24a")
            self.images[key] = ImageTk.PhotoImage(img.resize((width, height), Image.LANCZOS))
        return self.images[key]

    def _paint_button(self, button):
        if not hasattr(button, "skin_width"):
            button.skin_width, button.hot, button.pressed = 0, False, False

            def hover(on):
                button.hot = on
                self._paint_button(button)

            def press(on):
                button.pressed = on
                self._paint_button(button)

            def resize(event):
                if not str(button.cget("image")):
                    return
                current = button.skin.width()
                target = event.width - (button.winfo_reqwidth() - current)
                if target > 0 and abs(target - current) > 1:
                    button.skin_width = target
                    self._paint_button(button)

            button.bind("<Enter>", lambda e: hover(True), add="+")
            button.bind("<Leave>", lambda e: (hover(False), press(False)), add="+")
            button.bind("<ButtonPress-1>", lambda e: press(True), add="+")
            button.bind("<ButtonRelease-1>", lambda e: press(False), add="+")
            button.bind("<Configure>", resize, add="+")

        look = MODERN.get(self.theme)
        kind = getattr(button, "kind", "")
        base = button.master.cget("bg")

        if not look:
            font = ("Courier New", 9, "bold")
            metrics = tkfont.Font(font=font)
            extra = 68 if kind != "menu" else 22
            width = max(button.skin_width, metrics.measure(button.cget("text")) + extra)
            height = metrics.metrics("linespace") + (14 if kind == "menu" else 28)
            button.skin = self._retro_button_image(width, height, base, kind,
                                                   pressed=button.pressed, hot=button.hot)
            fg = "#000000" if not (button.pressed and kind in ("primary", "danger")) else "#ffffff"
            button.config(image=button.skin, compound="center", font=font, fg=fg, activeforeground=fg,
                          bg=base, activebackground=base, bd=0, padx=0, pady=0, highlightthickness=0,
                          relief="flat", overrelief="flat")
            return

        font = ("Segoe UI", 10, "bold" if kind == "primary" else "normal")
        metrics = tkfont.Font(font=font)
        width = max(button.skin_width, metrics.measure(button.cget("text")) + 30)
        height = metrics.metrics("linespace") + (10 if kind == "menu" else 16)
        fg, edge = TEXT, look["border"]
        top, bottom = look["top"], look["bottom"]
        if kind == "menu":
            top = bottom = look["hover"] if button.hot else base
            edge = None
        elif kind == "primary":
            top, bottom, fg, edge = look["accent"], look["accent2"], "#ffffff", None
        elif kind == "danger":
            top, bottom, fg, edge = "#e11d48", "#be123c", "#ffffff", None
        elif button.hot:
            top, bottom, fg, edge = look["hover"], look["top"], look["accent"] if self.theme == "Dark" else TEXT, look["accent"]
        button.skin = self._shape(width, height, base, top, bottom, edge)
        button.config(image=button.skin, compound="center", font=font, fg=fg, activeforeground=fg,
                      bg=base, activebackground=base, bd=0, padx=0, pady=0, highlightthickness=0,
                      relief="flat", overrelief="flat")

    def tick(self):
        self.root.after(250, self.tick)
        data = self.data
        if not data or (abs(data[0]) < 0.5 and abs(data[1]) < 0.5):
            self.prev, self.low_count, self.fuel_ready = None, 0, False
            if self.simconnect_connected and self.facility_error:
                self.header_status.config(text="SIMCONNECT LIVE · AIRPORT DLL REQUIRED", fg=AMBER)
                self.status.config(text="Aircraft connected; airport facility data unavailable. Check Settings.")
            elif self.simconnect_connected:
                self.header_status.config(text="SIMCONNECT CONNECTED", fg=GREEN)
                self.status.config(text="Connected to MSFS 2024; waiting for aircraft telemetry…")
            else:
                self.header_status.config(text="WAITING FOR MSFS 2024…", fg=MUTED)
                self.status.config(text="Waiting for a flight in MSFS 2024…")
            self._last_fuel_args = None
            self.fuel_bar.delete("all")
            return

        lat, lon, fuel, capacity, heading_rad, altitude, gs, vs = data[:8]
        on_ground = len(data) > 8 and bool(data[8])
        cur = (float(lat), float(lon))
        heading_deg = math.degrees(float(heading_rad)) % 360
        fuel_pct = (100.0 * fuel / capacity) if capacity > 0 else None

        self.header_status.config(text="SIMCONNECT CONNECTED", fg=GREEN)
        fuel_text = f"Fuel {fuel_pct:.1f}%" if fuel_pct is not None else "Fuel n/a"
        self.status.config(text=(f"HDG {heading_deg:03.0f}°   ALT {altitude:,.0f} ft   "
                                 f"GS {gs:.0f} kt   VS {vs:+.0f} fpm   {fuel_text}"))

        icon_key = int(round(heading_deg / 5) * 5) % 360
        if not self.plane:
            self.plane = self.map.set_marker(lat, lon, icon=self.plane_icon(heading_deg), icon_anchor="center")
            self.map.set_position(lat, lon)
        else:
            self.plane.set_position(lat, lon)
            if icon_key != self.icon_key:
                self.plane.change_icon(self.plane_icon(heading_deg))
        self.icon_key = icon_key
        self._trail(cur, float(altitude), float(gs), on_ground)

        try:
            limit = float(self.fuel_limit.get())
        except ValueError:
            limit = None
        self._draw_fuel(fuel_pct, limit)

        due = {}
        prev, self.prev = self.prev, cur
        if prev and haversine_nm(prev, cur) < 11:
            hit = None
            if self.corridor:
                route, limit_nm = self.corridor
                off = min(segment_nm(cur, a, b) for a, b in zip(route, route[1:]))
                if off <= limit_nm:
                    self.was_inside = True
                elif self.was_inside:
                    hit = f"More than {limit_nm:g} NM off course"
            elif len(self.points) >= 2:
                last, ends = len(self.points) - 2, self.endless.get()
                if any(crossed(a, b, prev, cur, ends and i == 0, ends and i == last)
                       for i, (a, b) in enumerate(zip(self.points, self.points[1:]))):
                    hit = "Line crossed"
            if hit:
                self.was_inside = False
                due[tuple(self.line_keys)] = hit

        if fuel_pct is not None and limit is not None and fuel_pct > limit:
            self.fuel_ready, self.low_count = True, 0
        elif self.fuel_ready and limit is not None and fuel_pct is not None and fuel_pct > 0:
            self.low_count += 1
        if self.low_count >= 4:
            keys = self.keys()
            if keys:
                self.fuel_ready, self.low_count = False, 0
                due.setdefault(tuple(keys), "Low fuel")
        for keys, reason in due.items():
            self.fire(keys, reason)

    def live_position(self):
        if not self.data:
            return None
        return float(self.data[0]), float(self.data[1])

    def centre(self):
        pos = self.live_position()
        if pos:
            self.map.set_position(*pos)
        elif self.plane:
            self.map.set_position(*self.plane.position)
        else:
            self.status.config(text="Aircraft position is not available yet.")

    def show_telemetry(self):
        win = self._dialog("Aircraft Status & Telemetry", "480x350")
        labels = {}
        titles = ("Connection status", "Latitude / Longitude", "True heading", "Altitude",
                  "Ground speed", "Vertical speed", "Fuel")
        for title in titles:
            row = tk.Frame(win, bg=CARD, padx=12, pady=7, relief="groove", bd=1)
            row.pack(fill="x", padx=10, pady=3)
            self._label(row, title, MUTED).pack(side="left")
            value = self._label(row, "Waiting for SimConnect...", TEXT, ("Tahoma", 9, "bold"))
            value.pack(side="right")
            labels[title] = value

        def update():
            if not win.winfo_exists():
                return
            d = self.data
            labels["Connection status"].config(
                text="CONNECTED" if d else "DISCONNECTED / WAITING",
                fg=GREEN if d else RED)
            if d:
                lat, lon, fuel, cap, hdg, alt, gs, vs = d[:8]
                vals = {
                    "Latitude / Longitude": f"{lat:.5f}, {lon:.5f}",
                    "True heading": f"{math.degrees(hdg) % 360:03.0f} deg",
                    "Altitude": f"{alt:,.0f} ft",
                    "Ground speed": f"{gs:.1f} kt",
                    "Vertical speed": f"{vs:+.0f} fpm",
                    "Fuel": f"{100*fuel/cap:.1f}%" if cap else "n/a",
                }
                for key, value in vals.items():
                    labels[key].config(text=value)
            win.after(500, update)
        update()

    def _dialog(self, title, geometry="520x440"):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry(geometry)
        win.configure(bg=BG)
        win.transient(self.root)
        win.after_idle(lambda: win.winfo_exists() and self._paint(win, THEMES[self.theme]))
        return win

    def set_theme(self, name):
        old = THEMES[self.theme]
        self.theme = name
        globals().update(THEMES[name])
        style = ttk.Style(self.root)
        if not hasattr(self, "ttk_base"):
            self.ttk_base, self.images = style.theme_use(), {}
            self.accent_line = tk.Label(self.map, bd=0)
        style.theme_use("clam" if name in MODERN else self.ttk_base)
        if name in MODERN:
            look = MODERN[name]
            w = 2400
            c_left = tuple(int(look["accent"][i:i + 2], 16) for i in (1, 3, 5))
            c_mid = tuple(int(look["glow"][i:i + 2], 16) for i in (1, 3, 5))
            c_right = tuple(int(look["accent2"][i:i + 2], 16) for i in (1, 3, 5))
            strip = Image.new("RGB", (w, 4))
            sdraw = ImageDraw.Draw(strip)
            for x in range(0, w, 4):
                u = x / max(1, w - 1)
                col = mix(c_left, c_mid, u * 2.0) if u < 0.5 else mix(c_mid, c_right, (u - 0.5) * 2.0)
                sdraw.rectangle((x, 0, x + 3, 3), fill=rgb_to_hex(col))
            self.accent_image = ImageTk.PhotoImage(strip)
            self.accent_line.config(image=self.accent_image)
            self.accent_line.place(x=0, y=0, relwidth=1, height=4)
        else:
            self.accent_line.place_forget()
        style.configure("TCombobox", fieldbackground=FIELD, background=BG, foreground=TEXT, arrowcolor=TEXT)
        style.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=TEXT)
        style.configure("Treeview.Heading", background=BG, foreground=TEXT)
        self._paint(self.root, old)
        if hasattr(self, "brand_badge"):
            self.brand_badge.config(fg=MODERN[name]["accent"] if name in MODERN else "#1b1c18")
        self._redraw_last_fuel()
        self._reload_map_tiles()

    def _paint(self, widget, old):
        new = THEMES[self.theme]
        groups = ((("bg", "selectcolor", "activebackground", "highlightbackground"), ("BG", "CARD", "FIELD")),
                  (("fg", "activeforeground"), ("TEXT", "MUTED")))
        for options, roles in groups:
            for option in options:
                try:
                    current = str(widget.cget(option)).lower()
                except (tk.TclError, ValueError, AttributeError):
                    continue
                for role in roles:
                    if current == old[role]:
                        widget.config(**{option: new[role]})
                        break
        kind = widget.winfo_class()
        look = MODERN.get(self.theme)
        if not hasattr(widget, "plain"):
            keys = ("font", "relief", "bd", "highlightthickness", "highlightbackground", "padx", "pady")
            widget.plain = {k: widget.cget(k) for k in keys if k in widget.keys()}
        if look and "font" in widget.plain and kind != "Button":
            actual = tkfont.Font(font=widget.plain["font"]).actual()
            if actual["family"] != "Consolas":
                widget.config(font=("Segoe UI", abs(actual["size"]) or 10, actual["weight"]))
        elif "font" in widget.plain and kind not in ("Button", "Checkbutton", "Radiobutton"):
            widget.config(font=widget.plain["font"])
        if kind in ("Entry", "Spinbox", "Listbox", "Text"):
            self._paint_field(widget)
        elif kind in ("Checkbutton", "Radiobutton"):
            self._paint_toggle(widget, kind)
        elif kind == "Menu":
            widget.config(bg=CARD, fg=TEXT,
                          activebackground=look["accent"] if look else "#000080",
                          activeforeground="#ffffff" if look else "#ffff00",
                          relief="flat" if look else "raised")
        elif kind == "Button":
            self._paint_button(widget)
        elif kind in ("Frame", "Label") and "relief" in widget.plain:
            if look:
                is_card = int(str(widget.plain.get("highlightthickness", 0))) == 1
                widget.config(relief="flat", bd=1 if is_card else 0)
                if is_card:
                    widget.config(highlightbackground=look["border"], padx=16, pady=12)
            else:
                widget.config(**{k: v for k, v in widget.plain.items() if k != "font"})
        for child in widget.winfo_children():
            self._paint(child, old)

    def _paint_field(self, box):
        look = MODERN.get(self.theme)
        box.config(bg=FIELD, fg=TEXT)
        kind = box.winfo_class()
        if kind != "Listbox":
            box.config(insertbackground=TEXT)
        if kind in ("Entry", "Spinbox"):
            box.config(disabledbackground=CARD, readonlybackground=CARD)
        if look:
            box.config(relief="flat", bd=6 if kind != "Listbox" else 4, highlightthickness=1,
                       highlightbackground=look["border"], highlightcolor=look["accent"])
        else:
            box.config(relief="sunken", bd=2, highlightthickness=1, highlightbackground="#8a8679", highlightcolor="#55544b")

    def _shape(self, width, height, base, top, bottom, edge=None, radius=11):
        key = (width, height, base, top, bottom, edge, radius)
        if key not in self.images:
            size = (width * 3, height * 3)
            image = Image.new("RGB", size, base)
            fill = Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top),
                                   Image.linear_gradient("L").resize(size))
            box = (0, 0, size[0] - 1, size[1] - 1)
            mask = Image.new("L", size, 0)
            ImageDraw.Draw(mask).rounded_rectangle(box, radius * 3, fill=255)
            image.paste(fill, (0, 0), mask)
            if edge:
                ImageDraw.Draw(image).rounded_rectangle(box, radius * 3, outline=edge, width=3)
            self.images[key] = ImageTk.PhotoImage(image.resize((width, height), Image.LANCZOS))
        return self.images[key]

    def _retro_toggle_image(self, kind, on, base):
        """Render an extra-retro, tacky chunky 3D sunken checkbox or radio button."""
        key = ("retro_toggle_tacky", kind, on, base)
        if key not in self.images:
            size = 20
            s = 3
            sz = size * s
            img = Image.new("RGB", (sz, sz), base)
            d = ImageDraw.Draw(img)

            if kind == "Checkbutton":
                fill = "#00ff66" if on else "#f4f1e6"
                d.rectangle((2, 2, sz - 3, sz - 3), fill=fill, outline="#000000", width=3)
                bev = 5
                d.polygon([(5, 5), (sz - 6, 5), (sz - 6 - bev, 5 + bev), (5 + bev, 5 + bev)], fill="#555555")
                d.polygon([(5, 5), (5 + bev, 5 + bev), (5 + bev, sz - 6 - bev), (5, sz - 6)], fill="#555555")
                d.polygon([(5, sz - 6), (sz - 6, sz - 6), (sz - 6 - bev, sz - 6 - bev), (5 + bev, sz - 6 - bev)], fill="#ffffff")
                d.polygon([(sz - 6, 5), (sz - 6, sz - 6), (sz - 6 - bev, sz - 6 - bev), (sz - 6 - bev, 5 + bev)], fill="#ffffff")

                if on:
                    d.line([(13, 13), (sz - 14, sz - 14)], fill="#000000", width=9)
                    d.line([(sz - 14, 13), (13, sz - 14)], fill="#000000", width=9)
                    d.line([(14, 14), (sz - 15, sz - 15)], fill="#ff0000", width=4)
                    d.line([(sz - 15, 14), (14, sz - 15)], fill="#ff0000", width=4)
            else:
                d.ellipse((2, 2, sz - 3, sz - 3), fill="#f4f1e6", outline="#000000", width=3)
                d.arc((5, 5, sz - 6, sz - 6), start=135, end=315, fill="#555555", width=4)
                d.arc((5, 5, sz - 6, sz - 6), start=315, end=135, fill="#ffffff", width=4)
                if on:
                    d.ellipse((15, 15, sz - 16, sz - 16), fill="#ff00ff", outline="#000000", width=3)
                    d.ellipse((19, 19, 25, 25), fill="#ffffff")

            self.images[key] = ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))
        return self.images[key]

    def _paint_toggle(self, widget, kind):
        look = MODERN.get(self.theme)
        base = widget.master.cget("bg")
        if not look and widget is getattr(self, "precip_chk", None):
            font = ("Courier New", 9, "bold")
            width = tkfont.Font(font=font).measure(widget.cget("text")) + 68
            height = tkfont.Font(font=font).metrics("linespace") + 28
            widget.config(image=self._retro_button_image(width, height, base, ""),
                          selectimage=self._retro_button_image(width, height, base, "", pressed=True, hot=True),
                          compound="center", indicatoron=False, bd=0, padx=0, pady=0, font=font,
                          relief="flat", offrelief="flat", overrelief="flat", highlightthickness=0,
                          fg="#000000", activeforeground="#000000", bg=base, activebackground=base,
                          selectcolor=base)
            return
        if not look:
            off_img = self._retro_toggle_image(kind, False, base)
            on_img = self._retro_toggle_image(kind, True, base)
            widget.config(
                image=off_img, selectimage=on_img, compound="left",
                indicatoron=False, bd=3, relief="raised", offrelief="raised",
                overrelief="ridge", highlightthickness=1, highlightbackground="#000000",
                padx=8, pady=3, font=("Courier New", 9, "bold"),
                fg="#000000", activeforeground="#000000",
                bg="#d6d2c4", activebackground="#ffff99", selectcolor="#00ff66"
            )
            return

        icons = []
        for on in (False, True):
            key = ("toggle", kind, on, base, self.theme)
            if key not in self.images:
                wide = 40 if kind == "Checkbutton" else 20
                image = Image.new("RGB", (wide * 3, 60), base)
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle((0, 0, wide * 3 - 1, 59), 30, fill=look["accent"] if on else look["border"])
                if kind == "Checkbutton":
                    x = 63 if on else 3
                    draw.ellipse((x, 3, x + 53, 56), fill="#ffffff")
                else:
                    inset = 18 if on else 6
                    draw.ellipse((inset, inset, 59 - inset, 59 - inset), fill="#ffffff" if on else base)
                self.images[key] = ImageTk.PhotoImage(image.resize((wide, 20), Image.LANCZOS))
            icons.append(self.images[key])
        widget.config(image=icons[0], selectimage=icons[1], compound="left", indicatoron=False, bd=0,
                      relief="flat", offrelief="flat", overrelief="flat", highlightthickness=0, padx=6,
                      fg=TEXT, activeforeground=TEXT, bg=base, activebackground=base, selectcolor=base)

    def _section(self, parent, title):
        frame = tk.Frame(parent, bg=CARD, padx=12, pady=10,
                         highlightthickness=1, highlightbackground="#777777", relief="groove", bd=1)
        frame.pack(fill="x", padx=12, pady=6)
        self._label(frame, title, TEXT, ("Tahoma", 10, "bold")).pack(fill="x", pady=(0, 6))
        return frame

    def about(self):
        messagebox.showinfo(
            "About / data sources",
            "MSFS 2024 Flight Assistant\n\n"
            "• Live aircraft data: SimConnect / Python-SimConnect.\n"
            "• Airport layout: MSFS 2024 SimConnect Facility Data.\n"
            "• Auto-Find Airport (Taxiway Assistant): OpenStreetMap Overpass API + hub table.\n"
            "• Weather layer: RainViewer precipitation radar (composited over map).\n"
            "• Live METAR: AviationWeather.gov.\n"
            "• Live/route tracking: OpenSky Network ADS-B, FlightAware & ADS-B Exchange.\n"
            "• Charts: ChartFox, AirNav, SkyVector, FlightAware.",
            parent=self.root)

    # -------------------------------------------------------------------------
    # Line guard, Fuel assistant, Trail, Flight plans, Taxiway & Descent
    # -------------------------------------------------------------------------
    def _check(self, parent, text, var, command=None):
        tk.Checkbutton(parent, text=text, variable=var, command=command, bg=CARD, fg=TEXT,
                       selectcolor=BG, activebackground=CARD).pack(anchor="w")

    def open_line_guard(self):
        win = self._dialog("Line Guard", "460x560")
        f = self._section(win, "Option 1: draw a line")
        self._button(f, "Start drawing (click points on the map)", self.start_line).pack(fill="x", pady=3)
        self._button(f, "Finish line", self.finish_line).pack(fill="x", pady=3)
        self._check(f, "Extend beyond both ends", self.endless, self.draw_line)
        g = self._section(win, "Option 2: off course from the flight plan")
        self._label(g, "Allowed distance either side (NM)", MUTED).pack(anchor="w")
        tk.Entry(g, textvariable=self.offcourse_nm, bg=FIELD, fg=TEXT).pack(fill="x", pady=3)
        self._button(g, "Show safe area from flight plan", self.make_corridor).pack(fill="x")
        t = self._section(win, "Trigger")
        self._button(t, "Clear lines", self.clear_line).pack(fill="x", pady=3)
        self.line_button = self._button(t, f"Keybind: {key_text(self.line_keys)} (change)",
                                        lambda: self.record("line_keys"))
        self.line_button.pack(fill="x", pady=3)

    def finish_line(self):
        self.drawing = False
        self.status.config(text=f"Line finished with {len(self.points)} points.")

    def make_corridor(self):
        try:
            nm = float(self.offcourse_nm.get())
        except ValueError:
            nm = 0
        points = [fix[1] for fix in self.plan_fixes]
        if len(points) < 2 or not nm > 0:
            self.status.config(text="A flight plan with 2+ waypoints and positive NM distance are required.")
            return
        self.clear_line()
        for a, b in zip(points, points[1:]):
            total = haversine_nm(a, b)
            if total < 0.01:
                continue
            steps = int(total // 20) + 1
            leg = [a]
            for _ in range(steps - 1):
                leg.append(destination_point(leg[-1], initial_bearing(leg[-1], b), total / steps))
            leg.append(b)
            heading = [initial_bearing(p, b) for p in leg[:-1]]
            heading.append((initial_bearing(b, a) + 180) % 360)
            shape = [destination_point(p, h - 90, nm) for p, h in zip(leg, heading)]
            shape += [destination_point(b, heading[-1] + turn, nm) for turn in range(-60, 90, 30)]
            shape += [destination_point(p, h + 90, nm) for p, h in zip(leg[::-1], heading[::-1])]
            shape += [destination_point(a, heading[0] + turn, nm) for turn in range(120, 270, 30)]
            area = self.map.set_polygon(shape, fill_color="#66e066", outline_color="#66e066", border_width=0)
            self.map.canvas.itemconfig(area.canvas_polygon, stipple="gray50", outline="")
            self.line_ext.append(area)
        self.corridor = (points, nm)
        self.status.config(text=f"Safe area set: {nm:g} NM either side.")

    def _trail(self, pos, alt, gs, on_ground=False):
        if not self.tracking:
            return
        if on_ground:
            self.ground_alt = alt
        last = self.trail_last
        if last:
            moved = haversine_nm(last, pos)
            if moved < (0.015 if gs < 60 else 0.12):
                return
            if moved > 10:
                last = None
        cur_rgb = trail_rgb(alt, on_ground, self.ground_alt)
        if last is not None:
            seg_hex = rgb_to_hex(cur_rgb)
            self.trail.append(self.map.set_path([last, pos], color=seg_hex, width=4))
        self.trail_last = pos
        self.trail_last_rgb = cur_rgb

    def _erase_trail(self):
        for item in self.trail:
            item.delete()
        self.trail = []
        self.trail_last = None

    def clear_trail(self):
        self.cancel_flight()
        self.start_flight()
        self.status.config(text="Trail cleared: recording a new flight.")

    def start_flight(self):
        self._erase_trail()
        self.tracking = True
        self.status.config(text="Flight started: recording a new trail.")

    def cancel_flight(self):
        self._erase_trail()
        self.tracking = False
        self.status.config(text="Flight cancelled: trail removed.")

    def open_fuel_assistant(self):
        win = self._dialog("Fuel Assistant", "440x340")
        f = self._section(win, "Low-fuel trigger")
        tk.Spinbox(f, from_=1, to=99, textvariable=self.fuel_limit, bg=FIELD, fg=TEXT).pack(fill="x", pady=6)
        self.rec_button = self._button(f, self._record_button_text(), self.record)
        self.rec_button.pack(fill="x", pady=4)
        self._button(f, "Test key in 3 seconds", self.test).pack(fill="x", pady=4)

    def _record_button_text(self):
        return f"Keybind: {key_text(self.custom)} (change)" if self.custom else "Record keybind"

    def record(self, target="custom"):
        self.rec, self.record_target = [], target
        self.root.focus_set()
        self._set_key_button("Press your keys, then release…")

    def _set_key_button(self, text):
        button = getattr(self, "rec_button" if self.record_target == "custom" else "line_button", None)
        if button is not None and button.winfo_exists():
            button.config(text=text)

    def key_down(self, event):
        if self.rec is None:
            return
        vk = MODS.get(event.keysym, event.keycode)
        if vk not in [value for value, _ in self.rec]:
            name = chr(vk) if 0x30 <= vk <= 0x5A else event.keysym.replace("_L", "").replace("_R", " (right)")
            self.rec.append((vk, name))
        return "break"

    def key_up(self, event):
        if self.rec:
            keys, self.rec = self.rec, None
            setattr(self, self.record_target, keys)
            self._set_key_button(f"Keybind: {key_text(keys)} (change)")
            return "break"

    def keys(self):
        return self.custom

    def fire(self, keys, reason):
        hwnd = find_msfs()
        if not hwnd or not focus(hwnd):
            self.root.bell()
            self.status.config(text=f"{reason}: couldn't switch to MSFS.")
            return
        send(keys)
        self.status.config(text=f"{time.strftime('%H:%M:%S')}  {reason}: pressed {key_text(keys)}")

    def test(self):
        keys = self.keys()
        if keys:
            self.root.after(3000, lambda: self.fire(keys, "Test"))

    def start_line(self):
        self.clear_line()
        self.drawing = True
        self.status.config(text="Click points on the map, then press Finish line.")

    def clear_line(self):
        for item in self.line_markers + self.line_ext + ([self.line_path] if self.line_path else []):
            try:
                item.delete()
            except Exception:
                pass
        self.points, self.line_markers, self.line_ext, self.line_path, self.drawing = [], [], [], None, False
        self.corridor, self.was_inside = None, False

    def map_click(self, position):
        if not self.drawing:
            return
        self.points.append(position)
        self.line_markers.append(self.map.set_marker(*position, icon=self.dot(PINK), icon_anchor="center"))
        self.draw_line()

    def draw_line(self):
        for item in self.line_ext + ([self.line_path] if self.line_path else []):
            try:
                item.delete()
            except Exception:
                pass
        self.line_ext, self.line_path = [], None
        if len(self.points) < 2:
            return
        self.line_path = self.map.set_path(self.points, color=PINK, width=5)

    @staticmethod
    def _fix_parts(fix):
        if len(fix) >= 4:
            return fix[0], fix[1], fix[2], fix[3]
        return fix[0], fix[1], None, None

    @staticmethod
    def _fix_region(fix):
        return str(fix[4]).strip().upper() if len(fix) >= 5 else ""

    def route_text(self, fixes):
        names = [self._fix_parts(fix)[0] for fix in fixes]
        words = names[:1]
        for pair in zip(names, names[1:]):
            words += [self.route_via.get(pair, "DCT"), pair[1]]
        return " ".join(words)

    def _parse_route(self, text):
        client = self.facility_client
        if client is None:
            raise ValueError("MSFS 2024 must be connected to look up fixes.")
        words = [w.split("/")[0] for w in text.upper().split() if w and w != "DCT"]
        fixes = []
        for word in words:
            if len(word) == 4:
                pos = client.airport_position(word)
                fixes.append((word, tuple(pos), None, None, ""))
            else:
                found = client.resolve_waypoint(word)
                fixes.append((word, tuple(found["position"]), None, None, found.get("region", "")))
        return fixes

    def open_route_box(self, get_fixes, apply):
        win = self._dialog("Route text", "620x340")
        f = self._section(win, "Paste a route, e.g. EGLL DCT KENET DCT EGCC")
        box = tk.Text(f, height=7, wrap="word", font=("Consolas", 11))
        box.pack(fill="x")
        box.insert("1.0", self.route_text(get_fixes()))
        self._button(f, "Import this route", lambda: apply(self._parse_route(box.get("1.0", "end").strip()))).pack(fill="x", pady=3)

    def _set_flight_plan(self, fixes):
        self.clear_plan()
        self.plan_fixes = [(*self._fix_parts(fix), self._fix_region(fix)) for fix in fixes]
        positions = [fix[1] for fix in self.plan_fixes]
        if len(positions) > 1:
            self.plan_path = self.map.set_path(positions, color=BLUE, width=3)
        self.plan_marks = [self.map.set_marker(*pos, text=name, icon=self.dot(BLUE), icon_anchor="center")
                           for name, pos, _, _ in map(self._fix_parts, self.plan_fixes)]
        if positions:
            self.map.set_position(*positions[0])
        self.status.config(text=f"Loaded {len(self.plan_fixes)} flight-plan waypoint(s).")

    def load_plan(self):
        filename = filedialog.askopenfilename(filetypes=[("MSFS PLN", "*.pln"), ("Text/CSV", "*.txt *.csv")])
        if not filename:
            return
        try:
            fixes = []
            for waypoint in ET.parse(filename).getroot().iter("ATCWaypoint"):
                match = DMS.search(waypoint.findtext("WorldPosition", ""))
                if match:
                    g = match.groups()
                    lat, lon = [(int(g[i + 1]) + int(g[i + 2]) / 60 + float(g[i + 3]) / 3600)
                                * (-1 if g[i] in "SW" else 1) for i in (0, 4)]
                    fixes.append((waypoint.get("id", "WP"), (lat, lon), None, None, ""))
            if fixes:
                self._set_flight_plan(fixes)
        except Exception as exc:
            self.status.config(text=f"Couldn't read flight plan: {exc}")

    def save_text_plan(self):
        if not self.plan_fixes:
            return
        filename = filedialog.asksaveasfilename(defaultextension=".txt")
        if filename:
            with open(filename, "w", encoding="utf-8") as h:
                h.write(self.route_text(self.plan_fixes))

    def open_text_plan_editor(self):
        self.open_route_box(lambda: self.plan_fixes, self._set_flight_plan)

    def clear_plan(self):
        for item in self.plan_marks + ([self.plan_path] if self.plan_path else []):
            try:
                item.delete()
            except Exception:
                pass
        self.plan_fixes, self.plan_marks, self.plan_path = [], [], None

    def show_waypoints(self):
        win = self._dialog("Flight Plan Waypoints", "580x420")
        lb = tk.Listbox(win, bg=FIELD, fg=TEXT, font=("Consolas", 10))
        lb.pack(fill="both", expand=True, padx=12, pady=12)
        for name, pos, _, _ in map(self._fix_parts, self.plan_fixes):
            lb.insert("end", f"{name:<12} {pos[0]:.5f}, {pos[1]:.5f}")

    def load_airport(self, icao):
        icao = icao.strip().upper()
        if not ICAO_RE.fullmatch(icao):
            self.status.config(text="Enter a 4-character ICAO code (e.g. EGLL).")
            return
        if self.facility_client is None:
            self.status.config(text="MSFS 2024 SimConnect facility data is not connected.")
            return
        self.status.config(text=f"Loading {icao} airport layout...")

        def worker():
            try:
                ways, nodes, parking = self.facility_client.request_airport(icao)
                self.root.after(0, lambda: self._airport_loaded(icao, ways, nodes, parking))
            except Exception as exc:
                self.root.after(0, lambda e=str(exc): self.status.config(text=f"Airport load failed: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _airport_loaded(self, icao, ways, nodes, parking=None):
        self.clear_airport()
        self.airport_icao, self.airport_ways, self.airport_nodes = icao, ways, nodes
        self.airport_parking = parking or []
        self._build_taxi_graph()
        for way in ways:
            kind = way["tags"].get("aeroway")
            color = "#303030" if kind == "runway" else ("#c26a00" if kind == "taxiway" else "#999999")
            width = 7 if kind == "runway" else 2
            self.airport_paths.append(self.map.set_path(way["coords"], color=color, width=width))
        self.status.config(text=f"Loaded {icao}: {len(self.airport_parking)} parking stands.")

    def clear_airport(self):
        self.clear_taxi_route()
        for item in self.airport_paths + self.airport_labels:
            try:
                item.delete()
            except Exception:
                pass
        self.airport_paths, self.airport_labels = [], []
        self.airport_icao, self.airport_ways, self.airport_nodes, self.airport_parking = None, [], {}, []

    def _build_taxi_graph(self):
        self.taxi_graph, self.taxi_way_nodes, self.taxi_alias_nodes = {}, {}, {}
        for way in self.airport_ways:
            if way["tags"].get("aeroway") != "taxiway":
                continue
            node_ids = way["node_ids"]
            for alias in way_aliases(way["tags"]):
                self.taxi_alias_nodes.setdefault(alias, set()).update(node_ids)
            for a, b in zip(node_ids, node_ids[1:]):
                w = max(0.1, distance_m(self.airport_nodes[a], self.airport_nodes[b]))
                self.taxi_graph.setdefault(a, {})[b] = w
                self.taxi_graph.setdefault(b, {})[a] = w

    def _stand_names(self):
        return sorted({item["tags"]["ref"] for item in self.airport_parking})

    def calculate_taxi_route(self):
        if not self.airport_icao or not self.taxi_graph:
            self.status.config(text="Load an airport with taxiways first.")
            return
        pos = self.live_position()
        if not pos:
            self.status.config(text="Live aircraft position required.")
            return
        self.status.config(text="Taxi route calculation ready.")

    def clear_taxi_route(self):
        for item in self.taxi_route_items:
            try:
                item.delete()
            except Exception:
                pass
        self.taxi_route_items = []

    def open_taxiway_assistant(self):
        win = self._dialog("Taxiway Assistant", "620x640")
        f = self._section(win, "1. Select airport")
        self._label(f, "Enter a 4-character ICAO code, or press Auto Find Nearest.", MUTED).pack(fill="x")
        row = tk.Frame(f, bg=CARD)
        row.pack(fill="x", pady=7)
        self.airport_code_var = tk.StringVar(value=self.airport_icao or "")
        tk.Entry(row, textvariable=self.airport_code_var, bg=FIELD, fg=TEXT,
                 font=("Consolas", 11)).pack(side="left", fill="x", expand=True, ipady=4)
        self._button(row, "Auto Find Nearest",
                     lambda: self.auto_find_nearest_airport(self.airport_code_var, auto_load=True)).pack(side="left", padx=(8, 4))
        self._button(row, "Load ICAO",
                     lambda: self.load_airport(self.airport_code_var.get()),
                     kind="primary").pack(side="left")

        self.airport_dialog_status = self._label(f, f"Loaded airport: {self.airport_icao or 'none'}", MUTED)
        self.airport_dialog_status.pack(fill="x", pady=(4, 0))

        route = self._section(win, "2. Enter taxi route and destination")
        self.taxi_instruction = tk.StringVar(value="")
        tk.Entry(route, textvariable=self.taxi_instruction, bg=FIELD, fg=TEXT, font=("Consolas", 12)).pack(fill="x", pady=6)
        self.taxi_destination = tk.StringVar(value="")
        stands = ttk.Combobox(route, textvariable=self.taxi_destination, font=("Consolas", 12))
        stands.config(postcommand=lambda: stands.config(values=self._stand_names()))
        stands.pack(fill="x", pady=6)
        self._button(route, "Calculate and draw route", self.calculate_taxi_route, kind="primary").pack(fill="x", pady=3)
        self._button(route, "Clear drawn route", self.clear_taxi_route).pack(fill="x", pady=3)

    def open_descent_assistant(self):
        self.plot_quick_tod()

    def clear_descent(self):
        for item in self.descent_items + self.tod_items:
            try:
                item.delete()
            except Exception:
                pass
        self.descent_items = []
        self.tod_items = []


if __name__ == "__main__":
    if sys.stdout is None:
        log_dir = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "MSFS2024FlightAssistant")
        os.makedirs(log_dir, exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(log_dir, "log.txt"), "w", buffering=1, encoding="utf-8")
    root = tk.Tk()
    icon = os.path.join(RESOURCE_DIR, "app.ico")
    if os.path.isfile(icon):
        root.iconbitmap(default=icon)
    app = App(root)
    root.mainloop()
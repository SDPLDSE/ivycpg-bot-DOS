"""
IvyCPG Daily Automation Bot — NKA_CCR PNG + All-Branch Interactive HTML Dashboard
(Tab 1: DSE Summary | Tab 2: Store-Wise Details & Animated Route Map)
Source: Neon PostgreSQL (gps_productivity_report x daily_drcp_report)
Repository: SDPLDSE/ivycpg-bot-DOS
"""

import asyncio
import html
import json
import logging
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
from playwright.async_api import async_playwright
from sqlalchemy import create_engine, text

# ---------------------------------------------
# CONFIG (from GitHub Secrets / Environment)
# ---------------------------------------------
DATABASE_URL       = os.environ.get("DATABASE_URL", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# Optional override (YYYY-MM-DD); defaults strictly to today (IST)
REPORT_DATE_ENV    = os.environ.get("REPORT_DATE", "").strip()

# Preserved live URL for the interactive HTML dashboard (GitHub Pages on main /docs; NOT sent in Telegram message)
DASHBOARD_URL      = os.environ.get(
    "DASHBOARD_URL",
    "https://sdpldse.github.io/ivycpg-bot-DOS/",
).strip()

# Execution mode: "all" (local default), "build" (PNG + HTML), "send" (Telegram)
RUN_MODE           = os.environ.get("RUN_MODE", "all").strip().lower()

# Optional: set to "1" to also attach docs/index.html directly in Telegram
SEND_HTML_FILE     = os.environ.get("SEND_HTML_FILE", "0").strip() == "1"

# Include store contact phone numbers in docs/index.html (set "0" to hide)
INCLUDE_CONTACTS   = os.environ.get("INCLUDE_CONTACTS", "1").strip() != "0"

# Telegram PNG stays strictly filtered to Neyyattinkara
TARGET_BRANCH_CODE = "2002292082"
TARGET_BRANCH_TEXT = "neyyattinkara"

GPS_TABLE          = "gps_productivity_report"
DRCP_TABLE         = "daily_drcp_report"

OUTPUT_PNG         = "nka_ccr_report.png"
OUTPUT_HTML_PATH   = os.path.join("docs", "index.html")

# Optional manual STL override: {"SDNKA_MS102": "RAJESH R"}
MANUAL_STL_FALLBACK = {}

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
if not log.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(_handler)


def validate_env(mode: str):
    if mode in ("all", "build") and not DATABASE_URL:
        raise EnvironmentError("Missing required secret: DATABASE_URL")
    if mode in ("all", "send"):
        missing = [
            name for name, val in (
                ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
                ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
            ) if not val
        ]
        if missing:
            raise EnvironmentError(f"Missing required secret(s): {', '.join(missing)}")


def normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    return url


def pick_col(df: pd.DataFrame, candidates, required=True):
    norm_map = {re.sub(r"[^a-z0-9]", "", str(c).lower()): c for c in df.columns}
    for cand in candidates:
        key = re.sub(r"[^a-z0-9]", "", cand.lower())
        if key in norm_map:
            return norm_map[key]
    if required:
        raise KeyError(
            f"None of expected columns {candidates} found. Available: {list(df.columns)}"
        )
    return None


def parse_smart_date(series: pd.Series) -> pd.Series:
    def _one(val):
        if pd.isna(val):
            return pd.NaT
        if isinstance(val, (pd.Timestamp, datetime)):
            return pd.Timestamp(val).normalize()
        s = str(val).strip()
        if not s:
            return pd.NaT
        m_iso = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
        if m_iso:
            return pd.Timestamp(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        m_dmy = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
        if m_dmy:
            return pd.Timestamp(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
        return pd.to_datetime(s, dayfirst=True, errors="coerce")

    return series.apply(_one)


def parse_duration_seconds(val):
    if pd.isna(val):
        return None
    s = str(val).strip()
    if not s or s in ("-", "0"):
        return None
    parts = [p.strip() for p in s.split(":")]
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60
    return None


def parse_clock_seconds(val):
    if pd.isna(val):
        return None
    if hasattr(val, "hour") and hasattr(val, "minute") and hasattr(val, "second"):
        if val.hour == 0 and val.minute == 0 and val.second == 0:
            return None
        return val.hour * 3600 + val.minute * 60 + val.second
    s = str(val).strip()
    if not s or s in ("0", "00:00:00", "00:00", "-"):
        return None
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.hour * 3600 + dt.minute * 60 + dt.second
        except ValueError:
            continue
    dt_pd = pd.to_datetime(s, errors="coerce")
    if pd.isna(dt_pd):
        return None
    if dt_pd.hour == 0 and dt_pd.minute == 0 and dt_pd.second == 0:
        return None
    return dt_pd.hour * 3600 + dt_pd.minute * 60 + dt_pd.second


def fmt_clock_ampm(sec):
    if sec is None:
        return "—"
    sec = int(sec) % 86400
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{(h % 12 or 12):02d}:{m:02d}:{s:02d} {'AM' if h < 12 else 'PM'}"


def fmt_duration_hm(total_sec: int) -> str:
    if total_sec is None or total_sec < 0:
        return "0 hr 0 min"
    return f"{int(total_sec) // 3600} hr {(int(total_sec) % 3600) // 60} min"


def fmt_duration_hms(sec) -> str:
    if sec is None or sec < 0:
        return "—"
    sec = int(sec)
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}m {s:02d}s"


def clean_num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(
        series.astype(str).str.replace(r"[₹,\s]", "", regex=True),
        errors="coerce",
    ).fillna(0.0)


def clean_opt_num(val):
    if pd.isna(val):
        return None
    s = re.sub(r"[₹,\s]", "", str(val).strip())
    if not s or s.lower() in ("nan", "none", "null", "-", "na", "n/a"):
        return None
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def clean_text(val) -> str:
    if pd.isna(val):
        return ""
    s = re.sub(r"\s+", " ", str(val).strip())
    if s.lower() in ("nan", "none", "null"):
        return ""
    return s


def clean_phone(val) -> str:
    if pd.isna(val):
        return ""
    if isinstance(val, int) and val > 0:
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val) or val <= 0:
            return ""
        return str(int(round(val)))
    s = str(val).strip()
    if s.lower() in ("nan", "none", "null", "0", "-"):
        return ""
    return re.sub(r"\.0$", "", s)


def clean_bcode(val) -> str:
    if pd.isna(val):
        return ""
    return re.sub(r"\.0$", "", str(val).strip())


def extract_numeric_id(text_val: str):
    if not text_val:
        return None
    m = re.search(r"(\d{3,})\s*$", str(text_val).strip())
    return m.group(1) if m else None


def norm_key(val) -> str:
    if pd.isna(val):
        return ""
    return re.sub(r"\s+", " ", str(val).strip().upper())


def clean_role_value(val) -> str:
    if pd.isna(val):
        return ""
    s = re.sub(r"\s+", " ", str(val).strip().upper())
    if not s or s in ("NAN", "NONE", "NULL", "-", "NA", "N/A") or "VACANT" in s:
        return ""
    return s


def shorten_branch_name(name: str) -> str:
    s = str(name or "").strip()
    if not s:
        return "UNKNOWN"
    return s.split("_")[-1].strip() if "_" in s else s


def parse_valid_coords(lat_val, lng_val):
    lat = clean_opt_num(lat_val)
    lng = clean_opt_num(lng_val)
    if lat is None or lng is None:
        return None
    if abs(lat) > 90.0 or abs(lng) > 180.0:
        return None
    if abs(lat) < 0.01 and abs(lng) < 0.01:
        return None
    return (round(lat, 6), round(lng, 6))


def is_india_coords(coords) -> bool:
    if not coords:
        return False
    lat, lng = coords
    return 6.0 <= lat <= 38.0 and 68.0 <= lng <= 98.0


def haversine_km(c1, c2) -> float:
    lat1, lon1 = c1
    lat2, lon2 = c2
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def fetch_neon_tables():
    engine = create_engine(normalize_db_url(DATABASE_URL), pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            gps_df = pd.read_sql(text(f'SELECT * FROM public."{GPS_TABLE}"'), conn)
            drcp_df = pd.read_sql(text(f'SELECT * FROM public."{DRCP_TABLE}"'), conn)
    finally:
        engine.dispose()

    log.info(f"Loaded {GPS_TABLE}: {len(gps_df)} rows | cols={list(gps_df.columns)}")
    log.info(f"Loaded {DRCP_TABLE}: {len(drcp_df)} rows | cols={list(drcp_df.columns)}")
    return gps_df, drcp_df


def build_stl_maps(drcp_df: pd.DataFrame):
    if drcp_df.empty:
        log.warning("daily_drcp_report is empty; STL will show as UNASSIGNED.")
        return {}, {}, {}, ({}, {})

    bcode_col = pick_col(drcp_df, ["branchcode", "branch_code"], required=False)
    bname_col = pick_col(drcp_df, ["branchname", "branch_name", "branch_location", "branch"], required=False)
    code_col  = pick_col(drcp_df, ["dsecode", "dse_code"])
    name_col  = pick_col(drcp_df, ["dsename", "dse_name"], required=False)
    stl_col   = pick_col(drcp_df, ["stlname", "stl_name", "stl"], required=False)
    date_col  = pick_col(drcp_df, ["date", "visitdate", "report_date", "drcpdate"], required=False)

    log.info(
        f"DRCP mapped columns -> branchcode={bcode_col}, branchname={bname_col}, "
        f"dsecode={code_col}, dsename={name_col}, stl={stl_col}"
    )

    work = drcp_df.copy()
    work["_bcode"] = work[bcode_col].apply(clean_bcode) if bcode_col else ""
    work["_bname"] = work[bname_col].fillna("").astype(str).apply(shorten_branch_name) if bname_col else ""
    work["_code"]  = work[code_col].apply(norm_key)
    work["_name"]  = work[name_col].apply(norm_key) if name_col else ""
    work["_stl"]   = work[stl_col].apply(clean_role_value) if stl_col else ""

    if date_col:
        work["_dt"] = parse_smart_date(work[date_col])
        work = work.sort_values("_dt", ascending=False, na_position="last")

    def _pick_val(series):
        non_empty = series[series != ""]
        if non_empty.empty:
            return ""
        return non_empty.iloc[0] if date_col else non_empty.mode().iloc[0]

    def _pack(grp):
        return {
            "branch": _pick_val(grp["_bname"]),
            "stl": _pick_val(grp["_stl"]),
        }

    by_bcode_code, by_code, by_bcode_name, by_name, by_numid = {}, {}, {}, {}, {}

    valid_code = work[work["_code"] != ""]
    if bcode_col:
        for (bc, dc), grp in valid_code.groupby(["_bcode", "_code"], sort=False):
            if bc:
                by_bcode_code[(bc, dc)] = _pack(grp)

    for dc, grp in valid_code.groupby("_code", sort=False):
        packed = _pack(grp)
        by_code[dc] = packed
        nid = extract_numeric_id(dc)
        if nid and nid not in by_numid:
            by_numid[nid] = packed

    if name_col:
        valid_name = work[(work["_name"] != "") & (~work["_name"].str.contains("VACANT"))]
        if bcode_col:
            for (bc, dn), grp in valid_name.groupby(["_bcode", "_name"], sort=False):
                if bc:
                    by_bcode_name[(bc, dn)] = _pack(grp)
        for dn, grp in valid_name.groupby("_name", sort=False):
            packed = _pack(grp)
            by_name[dn] = packed
            nid = extract_numeric_id(dn)
            if nid and nid not in by_numid:
                by_numid[nid] = packed

    log.info(
        f"STL map ready: {len(by_code)} DSE codes | "
        f"unique STL={len({v['stl'] for v in by_code.values() if v['stl']})}"
    )
    return by_bcode_code, by_code, by_bcode_name, (by_name, by_numid)


def build_drcp_store_gps_map(drcp_df: pd.DataFrame):
    """Extracts fallback store GPS coordinates from daily_drcp_report."""
    empty_maps = ({}, {}, {}, {})
    if drcp_df.empty:
        return empty_maps

    ret_col = pick_col(
        drcp_df,
        ["retailercode", "retailer_code", "outletcode", "outlet_code", "storecode", "store_code", "customercode", "customer_code", "code"],
        required=False,
    )
    rname_col = pick_col(
        drcp_df,
        ["retailername", "retailer_name", "outletname", "outlet_name", "storename", "store_name", "customername", "customer_name"],
        required=False,
    )
    bcode_col = pick_col(drcp_df, ["branchcode", "branch_code"], required=False)
    dse_col   = pick_col(drcp_df, ["dsecode", "dse_code"], required=False)
    lat_col   = pick_col(
        drcp_df,
        [
            "latitude", "lat", "storelatitude", "store_latitude", "storelat", "store_lat",
            "retailerlatitude", "retailer_latitude", "retailerlat", "retailer_lat",
            "outletlatitude", "outlet_latitude", "outletlat", "outlet_lat",
            "visitlatitude", "visit_latitude", "geolat", "geo_lat", "gpslat", "gps_lat",
            "customerlatitude", "customer_lat",
        ],
        required=False,
    )
    lng_col   = pick_col(
        drcp_df,
        [
            "longitude", "lng", "lon", "long", "storelongitude", "store_longitude", "storelng", "store_lng", "storelon", "store_lon",
            "retailerlongitude", "retailer_longitude", "retailerlng", "retailer_lng", "retailerlon", "retailer_lon",
            "outletlongitude", "outlet_longitude", "outletlng", "outlet_lng", "outletlon", "outlet_lon",
            "visitlongitude", "visit_longitude", "geolng", "geo_lng", "geolon", "geo_lon", "gpslng", "gps_lng", "gpslon", "gps_lon",
            "customerlongitude", "customer_lng", "customer_lon",
        ],
        required=False,
    )
    combo_col = None
    if not lat_col or not lng_col:
        combo_col = pick_col(
            drcp_df,
            ["gps", "gpscoordinates", "gps_coordinates", "latlng", "lat_lng", "latlon", "lat_lon", "location", "coordinates"],
            required=False,
        )

    log.info(
        f"DRCP GPS columns -> retcode={ret_col}, retname={rname_col}, "
        f"lat={lat_col}, lng={lng_col}, combo={combo_col}"
    )

    if (not lat_col or not lng_col) and not combo_col:
        log.warning("No GPS coordinate columns found in daily_drcp_report — DRCP coordinate fallback unavailable.")
        return empty_maps

    by_bcode_ret, by_ret, by_bcode_dse_name, by_bcode_name = {}, {}, {}, {}

    def _store_if_better(dct, key, coords):
        if key not in dct:
            dct[key] = coords
        elif not is_india_coords(dct[key]) and is_india_coords(coords):
            dct[key] = coords

    cols_to_iter = [c for c in (bcode_col, dse_col, ret_col, rname_col, lat_col, lng_col, combo_col) if c]
    sub = drcp_df[cols_to_iter].dropna(how="all")

    mapped_rows = 0
    for row in sub.itertuples(index=False, name=None):
        rmap = dict(zip(cols_to_iter, row))
        coords = None
        if lat_col and lng_col:
            coords = parse_valid_coords(rmap.get(lat_col), rmap.get(lng_col))
        elif combo_col:
            raw_c = clean_text(rmap.get(combo_col))
            if "," in raw_c:
                parts = raw_c.split(",", 1)
                coords = parse_valid_coords(parts[0], parts[1])
        if not coords:
            continue
        mapped_rows += 1

        bc = clean_bcode(rmap.get(bcode_col)) if bcode_col else ""
        dc = norm_key(rmap.get(dse_col)) if dse_col else ""
        rc = norm_key(rmap.get(ret_col)) if ret_col else ""
        rn = norm_key(rmap.get(rname_col)) if rname_col else ""

        if rc:
            if bc:
                _store_if_better(by_bcode_ret, (bc, rc), coords)
            _store_if_better(by_ret, rc, coords)
        if rn:
            if bc and dc:
                _store_if_better(by_bcode_dse_name, (bc, dc, rn), coords)
            if bc:
                _store_if_better(by_bcode_name, (bc, rn), coords)

    log.info(
        f"DRCP GPS lookup ready: {mapped_rows} coord rows | "
        f"{len(by_ret)} unique retailer codes | {len(by_bcode_name)} branch+name keys"
    )
    return by_bcode_ret, by_ret, by_bcode_dse_name, by_bcode_name


def lookup_drcp_gps(branch_code, dse_code, ret_code, ret_name, gps_maps):
    by_bcode_ret, by_ret, by_bcode_dse_name, by_bcode_name = gps_maps
    bc = clean_bcode(branch_code)
    dc = norm_key(dse_code)
    rc = norm_key(ret_code)
    rn = norm_key(ret_name)

    if bc and rc and (bc, rc) in by_bcode_ret:
        return by_bcode_ret[(bc, rc)]
    if rc and rc in by_ret:
        return by_ret[rc]
    if bc and dc and rn and (bc, dc, rn) in by_bcode_dse_name:
        return by_bcode_dse_name[(bc, dc, rn)]
    if bc and rn and (bc, rn) in by_bcode_name:
        return by_bcode_name[(bc, rn)]
    return None


def resolve_stl(branch_code, dse_code, dse_name, maps):
    by_bcode_code, by_code, by_bcode_name, (by_name, by_numid) = maps
    bc = clean_bcode(branch_code)
    ck = norm_key(dse_code)
    nk = norm_key(dse_name)
    nk_base = re.sub(r"(\s*_\s*\d+|\s*\([^)]*\))\s*$", "", nk).strip()

    hit = None
    if bc and ck and (bc, ck) in by_bcode_code:
        hit = by_bcode_code[(bc, ck)]
    elif ck and ck in by_code:
        hit = by_code[ck]
    elif bc and nk and (bc, nk) in by_bcode_name:
        hit = by_bcode_name[(bc, nk)]
    elif bc and nk_base and (bc, nk_base) in by_bcode_name:
        hit = by_bcode_name[(bc, nk_base)]
    elif nk and nk in by_name:
        hit = by_name[nk]
    elif nk_base and nk_base in by_name:
        hit = by_name[nk_base]
    else:
        for cand in (nk, ck):
            nid = extract_numeric_id(cand)
            if nid and nid in by_numid:
                hit = by_numid[nid]
                break

    manual_stl = MANUAL_STL_FALLBACK.get(ck, "")
    return {
        "branch": hit["branch"] if hit else "",
        "stl":    manual_stl or (hit["stl"] if hit else "") or "UNASSIGNED",
    }


def is_nka_record(rec) -> bool:
    return (
        rec["branch_code"] == TARGET_BRANCH_CODE
        or TARGET_BRANCH_TEXT in rec["branch"].lower()
    )


def build_all_branches_summary(gps_df: pd.DataFrame, drcp_df: pd.DataFrame):
    today_ist = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
    today_ist_str = today_ist.strftime("%d-%m-%Y")

    df = gps_df.replace(r"^\s*$", pd.NA, regex=True).dropna(how="all").copy()
    if df.empty:
        log.info(f"{GPS_TABLE} has 0 data rows (blank/headers-only).")
        return today_ist_str, [], []

    c_bcode      = pick_col(df, ["branch_code", "branchcode"], required=False)
    c_bname      = pick_col(df, ["branch_location", "branch_name", "branchname"], required=False)
    c_dsecode    = pick_col(df, ["dse_code", "dsecode"], required=False)
    c_dsename    = pick_col(df, ["dse_name", "dsename"])
    c_route      = pick_col(df, ["route_name", "routename", "route"], required=False)
    c_retcode    = pick_col(df, ["retailer_code", "retailercode", "outlet_code", "store_code"], required=False)
    c_retname    = pick_col(df, ["retailer_name", "retailername", "outlet_name", "store_name"], required=False)
    c_contact1   = pick_col(df, ["contact_number_1", "contact_number", "mobile_number", "phone", "contact1"], required=False)
    c_contact2   = pick_col(df, ["contact_number_2", "alt_phone", "contact2"], required=False)
    c_channel    = pick_col(df, ["channel_name", "channelname", "channel"], required=False)
    c_subchannel = pick_col(df, ["sub_channel_name", "subchannelname", "sub_channel"], required=False)
    c_inmkt      = pick_col(df, ["in_market_status", "inmarketstatus"], required=False)
    c_daystart   = pick_col(df, ["day_start_time", "daystarttime"], required=False)
    c_date       = pick_col(df, ["date", "visit_date", "report_date"], required=False)
    c_start      = pick_col(df, ["start_time", "starttime"], required=False)
    c_end        = pick_col(df, ["end_time", "endtime"], required=False)
    c_intime     = pick_col(df, ["intime", "in_time"], required=False)
    c_dist       = pick_col(df, ["distance_travelled", "distancetravelled", "distance"], required=False)
    c_order      = pick_col(df, ["order_value", "ordervalue"])
    c_prod       = pick_col(df, ["productivity"])
    c_p1m        = pick_col(df, ["visit_p1m_ach", "p1m_ach"], required=False)
    c_p3m        = pick_col(df, ["visit_p3m_ach", "p3m_ach"], required=False)
    c_ipdp       = pick_col(df, ["visit_ip_dp_ach", "visit_fb_ach", "ip_dp_ach"], required=False)
    c_reason     = pick_col(df, ["reason"], required=False)
    c_lat        = pick_col(df, ["visit_latitude", "latitude", "lat", "store_lat", "store_latitude"], required=False)
    c_lng        = pick_col(df, ["visit_longitude", "longitude", "lng", "lon", "store_lng", "store_longitude"], required=False)
    c_dev_m      = pick_col(df, ["deviation_in_meter", "deviation_meter", "deviation_in_m"], required=False)
    c_dev        = pick_col(df, ["deviation"], required=False)
    c_dev_reason = pick_col(df, ["reason_for_deviation", "deviation_reason"], required=False)
    c_onroute    = pick_col(df, ["on_route", "onroute"])
    c_remarks    = pick_col(df, ["remarks", "remark"], required=False)

    if not c_bcode and not c_bname:
        raise KeyError("gps_productivity_report has neither branch_code nor branch_location/branch_name.")

    report_date_str = today_ist_str
    if c_date:
        df["_dt"] = parse_smart_date(df[c_date])
        if REPORT_DATE_ENV:
            target_dt = pd.to_datetime(REPORT_DATE_ENV).normalize()
            df = df[df["_dt"] == target_dt].copy()
            report_date_str = target_dt.strftime("%d-%m-%Y")
        else:
            valid_dates = df["_dt"].dropna()
            if valid_dates.empty or valid_dates.max().date() != today_ist:
                latest_label = valid_dates.max().strftime("%d-%m-%Y") if not valid_dates.empty else "none"
                log.info(f"No data for today ({today_ist_str}); latest valid date in DB is {latest_label}.")
                return today_ist_str, [], []
            df = df[df["_dt"] == pd.Timestamp(today_ist)].copy()

    df = df[df[c_dsename].notna()].copy()
    if df.empty:
        log.info(f"No valid DSE rows for {report_date_str}.")
        return report_date_str, [], []

    df["_row_order"]  = range(len(df))
    df["_bcode"]      = df[c_bcode].apply(clean_bcode) if c_bcode else ""
    df["_bname"]      = df[c_bname].fillna("").astype(str).apply(shorten_branch_name) if c_bname else ""
    df["_dse_name"]   = df[c_dsename].astype(str).str.strip()
    df["_dse_code"]   = df[c_dsecode].fillna("").astype(str).str.strip() if c_dsecode else ""
    df["_ret_code"]   = df[c_retcode].fillna("").astype(str).str.strip() if c_retcode else ""
    df["_on_route"]   = df[c_onroute].fillna("").astype(str).str.strip().str.upper()
    df["_prod"]       = df[c_prod].fillna("").astype(str).str.strip().str.upper()
    df["_reason"]     = df[c_reason].fillna("").astype(str).str.strip().str.lower() if c_reason else ""
    df["_dev_eff"]    = (
        df[c_dev].apply(lambda x: "YES" if pd.isna(x) or str(x).strip() == "" else str(x).strip().upper())
        if c_dev else "NO"
    )
    df["_order_raw"]  = clean_num(df[c_order])
    df["_intime_sec"] = df[c_intime].apply(parse_duration_seconds) if c_intime else None
    df["_has_intime"] = df["_intime_sec"].notna()
    df["_start_sec"]  = df[c_start].apply(parse_clock_seconds) if c_start else None
    df["_end_sec"]    = df[c_end].apply(parse_clock_seconds) if c_end else None

    stl_maps = build_stl_maps(drcp_df)
    gps_maps = build_drcp_store_gps_map(drcp_df)

    records = []
    store_rows = []
    unmatched_stl = []
    gps_stats = {"V": 0, "D": 0, "N": 0}

    group_keys = ["_bcode", "_bname", "_dse_code", "_dse_name"]
    for (bcode, bname, dse_code, dse_name), sub in df.groupby(group_keys, sort=False):
        stl_info = resolve_stl(bcode, dse_code, dse_name, stl_maps)
        branch_label = bname if bname and bname != "UNKNOWN" else (stl_info["branch"] or bcode or "UNKNOWN")

        on_r = sub[sub["_on_route"] == "YES"]
        plan = len(on_r)
        visited = int(on_r["_has_intime"].sum())
        prod = int((on_r["_prod"] == "YES").sum())

        pos_ord = sub[sub["_order_raw"] > 0]
        if c_retcode:
            valid_ret = pos_ord.loc[pos_ord["_ret_code"] != "", "_ret_code"]
            blank_ret_rows = int((pos_ord["_ret_code"] == "").sum())
            total_stores = int(valid_ret.nunique()) + blank_ret_rows
        else:
            total_stores = int(len(pos_ord))

        order_raw = float(sub["_order_raw"].sum())

        non_dev_starts = sub.loc[sub["_start_sec"].notna() & (sub["_dev_eff"] == "NO"), "_start_sec"]
        start_sec = int(non_dev_starts.min()) if not non_dev_starts.empty else None
        all_ends = sub.loc[sub["_end_sec"].notna(), "_end_sec"]
        end_sec = int(all_ends.max()) if not all_ends.empty else None
        total_sec = int(sub["_intime_sec"].dropna().sum())

        dev = int(((sub["_dev_eff"] == "YES") & (sub["_on_route"] == "YES")).sum())
        orc = int(((on_r["_reason"] == "off-route collection") & (on_r["_prod"] == "NO")).sum())
        stk = int(((on_r["_reason"] == "stock available") & (on_r["_prod"] == "NO")).sum())
        par = int(((on_r["_reason"] == "pending ar") & (on_r["_prod"] == "NO")).sum())
        scl = int(((on_r["_reason"] == "store closed") & (on_r["_prod"] == "NO")).sum())

        dse_items = []
        for _, srow in sub.iterrows():
            on_route_bool = srow["_on_route"] == "YES"
            has_intime = bool(srow["_has_intime"])
            s_sec = int(srow["_start_sec"]) if pd.notna(srow["_start_sec"]) else None
            e_sec = int(srow["_end_sec"]) if pd.notna(srow["_end_sec"]) else None
            it_sec = int(srow["_intime_sec"]) if pd.notna(srow["_intime_sec"]) else None

            if on_route_bool:
                status = "C" if has_intime else "N"
            else:
                status = "O"

            is_covered_seq = has_intime or (s_sec is not None)
            ret_code_str = clean_text(srow[c_retcode]) if c_retcode else ""
            ret_name_str = clean_text(srow[c_retname]) if c_retname else (ret_code_str or "Unknown Store")

            coords = parse_valid_coords(
                srow[c_lat] if c_lat else None,
                srow[c_lng] if c_lng else None,
            )
            if coords:
                gps_src = "V"
            else:
                fb = lookup_drcp_gps(bcode, dse_code, ret_code_str, ret_name_str, gps_maps)
                if fb:
                    coords = fb
                    gps_src = "D"
                else:
                    gps_src = "N"
            gps_stats[gps_src] += 1

            raw_dist = clean_opt_num(srow[c_dist]) if c_dist else None
            dist_m = int(round(raw_dist)) if (raw_dist is not None and raw_dist >= 0) else None
            raw_devm = clean_opt_num(srow[c_dev_m]) if c_dev_m else None
            dev_m = round(raw_devm, 1) if (raw_devm is not None and raw_devm >= 0) else None
            day_start_sec = parse_clock_seconds(srow[c_daystart]) if c_daystart else None

            dse_items.append({
                "_is_seq": is_covered_seq,
                "_sort_start": s_sec if s_sec is not None else (e_sec if e_sec is not None else 999999),
                "_sort_end": e_sec if e_sec is not None else 999999,
                "_row_order": int(srow["_row_order"]),
                "branch": branch_label,
                "stl": stl_info["stl"],
                "dse_code": dse_code,
                "dse": dse_name,
                "route": clean_text(srow[c_route]) if c_route else "",
                "ret_code": ret_code_str,
                "ret_name": ret_name_str,
                "contact1": clean_phone(srow[c_contact1]) if (INCLUDE_CONTACTS and c_contact1) else "",
                "contact2": clean_phone(srow[c_contact2]) if (INCLUDE_CONTACTS and c_contact2) else "",
                "channel": clean_text(srow[c_channel]) if c_channel else "",
                "sub_channel": clean_text(srow[c_subchannel]) if c_subchannel else "",
                "in_mkt": clean_text(srow[c_inmkt]) if c_inmkt else "",
                "day_start": fmt_clock_ampm(day_start_sec) if day_start_sec is not None else "",
                "start_sec": s_sec,
                "start_str": fmt_clock_ampm(s_sec),
                "end_sec": e_sec,
                "end_str": fmt_clock_ampm(e_sec),
                "intime_sec": it_sec,
                "intime_str": fmt_duration_hms(it_sec),
                "dist_m": dist_m,
                "order_val": round(float(srow["_order_raw"]), 2),
                "prod": "Yes" if srow["_prod"] == "YES" else "No",
                "reason": clean_text(srow[c_reason]) if c_reason else "",
                "lat": coords[0] if coords else None,
                "lng": coords[1] if coords else None,
                "gps_src": gps_src,
                "dev": "Yes" if srow["_dev_eff"] == "YES" else "No",
                "dev_m": dev_m,
                "dev_reason": clean_text(srow[c_dev_reason]) if c_dev_reason else "",
                "on_route": "Yes" if on_route_bool else "No",
                "status": status,
                "remarks": clean_text(srow[c_remarks]) if c_remarks else "",
                "p1m": clean_text(srow[c_p1m]) if c_p1m else "",
                "p3m": clean_text(srow[c_p3m]) if c_p3m else "",
                "ipdp": clean_text(srow[c_ipdp]) if c_ipdp else "",
            })

        dse_items.sort(key=lambda x: (0 if x["_is_seq"] else 1, x["_sort_start"], x["_sort_end"], x["_row_order"]))
        seq_counter = 0
        prev_coords = None
        prev_end_sec = None
        dse_gps_km = 0.0
        dse_erp_m = 0

        for it in dse_items:
            if it["dist_m"] is not None:
                dse_erp_m += it["dist_m"]

            if it["_is_seq"]:
                seq_counter += 1
                it["seq"] = seq_counter
                if prev_end_sec is not None and it["start_sec"] is not None:
                    diff_s = it["start_sec"] - prev_end_sec
                    it["gap_sec"] = diff_s if diff_s >= 0 else 0
                else:
                    it["gap_sec"] = None
                if it["end_sec"] is not None:
                    prev_end_sec = it["end_sec"]
                elif it["start_sec"] is not None:
                    prev_end_sec = it["start_sec"]

                if it["lat"] is not None and it["lng"] is not None:
                    cur_c = (it["lat"], it["lng"])
                    if prev_coords is not None:
                        leg = haversine_km(prev_coords, cur_c)
                        it["leg_km"] = round(leg, 3)
                        dse_gps_km += leg
                    else:
                        it["leg_km"] = 0.0
                    prev_coords = cur_c
                else:
                    it["leg_km"] = None
            else:
                it["seq"] = 0
                it["gap_sec"] = None
                it["leg_km"] = None

            store_rows.append([
                it["branch"], it["stl"], it["dse_code"], it["dse"], it["route"], it["seq"],
                it["ret_code"], it["ret_name"], it["contact1"], it["contact2"],
                it["channel"], it["sub_channel"], it["status"], it["on_route"],
                it["start_str"], it["end_str"], it["intime_str"],
                it["intime_sec"] if it["intime_sec"] is not None else -1,
                it["start_sec"] if it["start_sec"] is not None else -1,
                it["gap_sec"] if it["gap_sec"] is not None else -1,
                it["leg_km"] if it["leg_km"] is not None else -1,
                it["dist_m"] if it["dist_m"] is not None else -1,
                it["order_val"], it["prod"], it["reason"],
                it["lat"], it["lng"], it["gps_src"],
                it["dev"], it["dev_m"] if it["dev_m"] is not None else -1, it["dev_reason"],
                it["in_mkt"], it["day_start"], it["p1m"], it["p3m"], it["ipdp"], it["remarks"],
            ])

        rec = {
            "branch_code":  bcode,
            "branch":       branch_label,
            "stl":          stl_info["stl"],
            "dse":          dse_name,
            "dse_code":     dse_code,
            "plan":         plan,
            "visited":      visited,
            "prod":         prod,
            "total_stores": total_stores,
            "order_raw":    round(order_raw, 2),
            "start_str":    fmt_clock_ampm(start_sec),
            "end_str":      fmt_clock_ampm(end_sec),
            "total_str":    fmt_duration_hm(total_sec),
            "dev":          dev,
            "orc":          orc,
            "stk":          stk,
            "par":          par,
            "scl":          scl,
            "not_vis":      plan - visited,
            "gps_km":       round(dse_gps_km, 2),
            "erp_km":       round(dse_erp_m / 1000.0, 2),
        }
        records.append(rec)
        if stl_info["stl"] == "UNASSIGNED" and is_nka_record(rec):
            unmatched_stl.append(f"{dse_name} ({dse_code})")

    if unmatched_stl:
        log.warning(f"NKA DSEs without STL match: {unmatched_stl}")
    log.info(
        f"Computed {len(records)} DSE records & {len(store_rows)} store rows across "
        f"{len({r['branch'] for r in records})} branch(es) for {report_date_str} | "
        f"GPS sources -> Visit={gps_stats['V']}, DRCP={gps_stats['D']}, Missing={gps_stats['N']}"
    )
    return report_date_str, records, store_rows


def group_by_stl(rows):
    grouped = {}
    for rec in rows:
        grouped.setdefault(rec["stl"], []).append(rec)
    stl_order = sorted(k for k in grouped if k != "UNASSIGNED")
    if "UNASSIGNED" in grouped:
        stl_order.append("UNASSIGNED")
    return [
        (stl, sorted(grouped[stl], key=lambda r: (-(r["prod"] / r["plan"] if r["plan"] else 0), -r["order_raw"], r["dse"])))
        for stl in stl_order
    ]


def agg_metrics(rows):
    plan = sum(r["plan"] for r in rows)
    visited = sum(r["visited"] for r in rows)
    prod = sum(r["prod"] for r in rows)
    total_stores = sum(r["total_stores"] for r in rows)
    order_raw = sum(r["order_raw"] for r in rows)
    dev = sum(r["dev"] for r in rows)
    return {
        "plan": plan,
        "visited": visited,
        "prod": prod,
        "prod_pct": (prod / plan * 100.0) if plan else 0.0,
        "total_stores": total_stores,
        "order_lakhs": order_raw / 100000.0,
        "dev": dev,
        "comp_pct": ((plan - dev) / plan * 100.0) if plan else 0.0,
        "orc": sum(r["orc"] for r in rows),
        "stk": sum(r["stk"] for r in rows),
        "par": sum(r["par"] for r in rows),
        "scl": sum(r["scl"] for r in rows),
        "not_vis": plan - visited,
    }


def pill_class(pct, good_thr, warn_thr):
    if pct >= good_thr:
        return "pill-good"
    if pct >= warn_thr:
        return "pill-warn"
    return "pill-low"


def render_nka_png_html(report_date_str, ordered_groups, all_rows):
    grand = agg_metrics(all_rows)
    body_html = []
    for stl, rows in ordered_groups:
        stl_esc = html.escape(stl)
        n_dse = len(rows)
        body_html.append(f"""
          <tr class="stl-banner">
            <td colspan="17"><span class="sq-maroon"></span>&nbsp;STL: {stl_esc}
              <span class="stl-count">({n_dse} DSE{"s" if n_dse != 1 else ""})</span>
            </td>
          </tr>""")
        for i, r in enumerate(rows):
            pp = (r["prod"] / r["plan"] * 100.0) if r["plan"] else 0.0
            cp = ((r["plan"] - r["dev"]) / r["plan"] * 100.0) if r["plan"] else 0.0
            dse_lbl = html.escape(r["dse"])
            body_html.append(f"""
              <tr class="data-row {'row-alt' if i % 2 else ''}">
                <td class="col-dse">{dse_lbl}</td>
                <td class="num">{r["plan"]}</td>
                <td class="num">{r["visited"]}</td>
                <td class="num">{r["prod"]}</td>
                <td class="num"><span class="pill {pill_class(pp, 70, 45)}">{pp:.0f}%</span></td>
                <td class="num col-ts">{r["total_stores"]}</td>
                <td class="num ord">{r["order_raw"] / 100000.0:.2f}</td>
                <td class="tm">{r["start_str"]}</td>
                <td class="tm">{r["end_str"]}</td>
                <td class="tm">{r["total_str"]}</td>
                <td class="num {'flag-warn' if r['dev'] > 0 else ''}">{r["dev"]}</td>
                <td class="num"><span class="pill {pill_class(cp, 95, 85)}">{cp:.0f}%</span></td>
                <td class="num">{r["orc"]}</td>
                <td class="num">{r["stk"]}</td>
                <td class="num {'flag-warn' if r['par'] >= 5 else ''}">{r["par"]}</td>
                <td class="num {'flag-warn' if r['scl'] >= 3 else ''}">{r["scl"]}</td>
                <td class="num {'flag-bad' if r['not_vis'] > 0 else ''}">{r["not_vis"]}</td>
              </tr>""")
        st = agg_metrics(rows)
        body_html.append(f"""
          <tr class="stl-subtotal">
            <td class="col-dse">Subtotal — {stl_esc}</td>
            <td class="num">{st["plan"]}</td><td class="num">{st["visited"]}</td>
            <td class="num">{st["prod"]}</td><td class="num">{st["prod_pct"]:.2f}%</td>
            <td class="num col-ts-sub">{st["total_stores"]}</td>
            <td class="num ord">{st["order_lakhs"]:.2f}</td>
            <td class="tm">—</td><td class="tm">—</td><td class="tm">—</td>
            <td class="num">{st["dev"]}</td><td class="num">{st["comp_pct"]:.2f}%</td>
            <td class="num">{st["orc"]}</td><td class="num">{st["stk"]}</td>
            <td class="num">{st["par"]}</td><td class="num">{st["scl"]}</td>
            <td class="num">{st["not_vis"]}</td>
          </tr>""")

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  @page {{ size: 1360px 900px; margin: 0; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: "Liberation Sans", "DejaVu Sans", Arial, sans-serif; background: #F4F1EA; padding: 16px; color: #1F2421; }}
  #report-card {{ width: 1320px; background: #FFFFFF; border: 2px solid #22382B; box-shadow: 0 3px 0 #22382B; }}
  .header {{ background: #22382B; color: #F8F5EE; padding: 12px 16px; border-bottom: 3px solid #8C2D2D; width: 100%; border-collapse: collapse; }}
  .header td {{ vertical-align: middle; }}
  .badge-branch {{ display: inline-block; background: #8C2D2D; color: #FFFDF8; font-weight: 700; font-size: 16px; letter-spacing: 0.8px; padding: 4px 12px; border: 1px solid #C89B6E; margin-right: 10px; }}
  .title-text {{ display: inline-block; font-size: 15.5px; font-weight: 700; letter-spacing: 0.4px; vertical-align: middle; }}
  .sub-text {{ display: block; font-size: 11px; color: #D2DCCE; margin-top: 3px; }}
  .date-box {{ display: inline-block; background: #C97D2E; color: #FFFFFF; font-weight: 700; font-size: 14.5px; padding: 5px 14px; border: 1px solid #F3D5A5; letter-spacing: 0.6px; }}
  .kpi-strip {{ width: 100%; border-collapse: collapse; background: #EAE5D8; border-bottom: 2px solid #22382B; }}
  .kpi-cell {{ text-align: center; padding: 9px 5px; border-right: 1px solid #C6BEAA; }}
  .kpi-cell:last-child {{ border-right: none; }}
  .kpi-label {{ font-size: 9px; font-weight: 700; color: #4D534B; letter-spacing: 0.6px; text-transform: uppercase; }}
  .kpi-val {{ font-size: 18px; font-weight: 700; color: #1F3528; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .kpi-val.accent {{ color: #8C2D2D; }}
  .kpi-val.ts-accent {{ color: #2D5A27; }}
  .report-tbl {{ width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 11px; }}
  .report-tbl th {{ background: #6B9E44; color: #FFFFFF; font-weight: 700; border: 1px solid #496F2C; padding: 6px 2px; text-align: center; font-size: 9.5px; line-height: 1.25; }}
  .report-tbl th.th-dse {{ text-align: left; padding: 8px 10px; vertical-align: bottom; font-size: 11.5px; width: 245px; background: #558234; }}
  .report-tbl th.th-ts {{ background: #4F7D30; }}
  .report-tbl th.th-vert {{ height: 74px; vertical-align: middle; }}
  .stl-banner td {{ background: #E8E1D0; color: #22382B; font-weight: 700; font-size: 11px; padding: 6px 10px; border: 1px solid #B9B09A; border-left: 4px solid #8C2D2D; }}
  .sq-maroon {{ display: inline-block; width: 7px; height: 7px; background: #8C2D2D; vertical-align: middle; margin-bottom: 1px; }}
  .stl-count {{ font-weight: 400; color: #5C5546; font-size: 10px; }}
  .data-row td {{ border: 1px solid #C8D2BC; padding: 6px 4px; white-space: nowrap; background: #FFFFFF; font-variant-numeric: tabular-nums; }}
  .data-row.row-alt td {{ background: #F6F9F2; }}
  td.col-dse {{ text-align: left; padding-left: 10px !important; padding-right: 6px !important; font-weight: 600; color: #1F2421; overflow: hidden; text-overflow: ellipsis; }}
  td.col-ts {{ background: #EFF5E8 !important; color: #1E4620; font-weight: 700; }}
  td.col-ts-sub {{ background: #D2E3BF !important; color: #173311; font-weight: 700; }}
  td.num {{ text-align: center; }}
  td.ord {{ font-weight: 700; color: #1C4B33; }}
  td.tm {{ text-align: center; font-size: 10px; color: #363C35; }}
  .pill {{ display: inline-block; padding: 2px 6px; font-weight: 700; font-size: 10px; border-radius: 2px; min-width: 38px; text-align: center; }}
  .pill-good {{ background: #D9ECD0; color: #205218; border: 1px solid #9EC78C; }}
  .pill-warn {{ background: #FAE8C6; color: #7C4B00; border: 1px solid #E3BE78; }}
  .pill-low  {{ background: #F5D5D2; color: #8A1E1E; border: 1px solid #D99B95; }}
  .flag-warn {{ background: #FFF0D4 !important; color: #874E00; font-weight: 700; }}
  .flag-bad  {{ background: #FADAD7 !important; color: #8A1E1E; font-weight: 700; }}
  .stl-subtotal td {{ background: #DFEBD2; border: 1px solid #8FA876; padding: 6px 4px; font-weight: 700; font-size: 10.5px; color: #1C3116; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .grand-total td {{ background: #22382B; color: #FFFFFF; border: 1px solid #16241B; border-top: 3px double #C97D2E; padding: 8px 4px; font-weight: 700; font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .grand-total td.col-dse {{ color: #FFF5E1; letter-spacing: 0.4px; }}
  .grand-total td.ord {{ color: #F7D488; }}
  .grand-total td.ts-tot {{ color: #C5E8A8; }}
  .footer {{ background: #ECE7DA; border-top: 1px solid #C6BEAA; padding: 6px 12px; font-size: 9.5px; color: #4E493E; width: 100%; border-collapse: collapse; }}
  .sw {{ display: inline-block; width: 8px; height: 8px; vertical-align: middle; margin-right: 3px; margin-bottom: 1px; border: 1px solid rgba(0, 0, 0, 0.25); }}
</style>
</head>
<body>
<div id="report-card">
  <table class="header">
    <tr>
      <td>
        <span class="badge-branch">NKA_CCR</span>
        <span class="title-text">GPS &amp; Productivity Daily Summary — Neyyattinkara</span>
        <span class="sub-text">Sabari Distribution Pvt. Ltd. &nbsp;|&nbsp; Branch Code: {TARGET_BRANCH_CODE} &nbsp;|&nbsp; Split by STL</span>
      </td>
      <td style="text-align:right; width:170px;"><span class="date-box">{html.escape(report_date_str)}</span></td>
    </tr>
  </table>
  <table class="kpi-strip">
    <tr>
      <td class="kpi-cell"><div class="kpi-label">Plan Calls</div><div class="kpi-val">{grand["plan"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Visited</div><div class="kpi-val">{grand["visited"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Productive</div><div class="kpi-val">{grand["prod"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Prod %</div><div class="kpi-val accent">{grand["prod_pct"]:.2f}%</div></td>
      <td class="kpi-cell"><div class="kpi-label">Total Stores</div><div class="kpi-val ts-accent">{grand["total_stores"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Order Value (&#8377; L)</div><div class="kpi-val">{grand["order_lakhs"]:.2f}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Compliance %</div><div class="kpi-val">{grand["comp_pct"]:.2f}%</div></td>
      <td class="kpi-cell"><div class="kpi-label">Deviation</div><div class="kpi-val">{grand["dev"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Not Visited</div><div class="kpi-val">{grand["not_vis"]}</div></td>
    </tr>
  </table>
  <table class="report-tbl">
    <thead>
      <tr>
        <th class="th-dse">DSE Name</th>
        <th class="th-vert" style="width:45px;">PLAN</th>
        <th class="th-vert" style="width:52px;">VISITED</th>
        <th class="th-vert" style="width:45px;">PROD</th>
        <th class="th-vert" style="width:56px;">PROD %</th>
        <th class="th-vert th-ts" style="width:56px;">TOTAL<br>STORES</th>
        <th class="th-vert" style="width:56px;">ORDER<br>(&#8377; L)</th>
        <th class="th-vert" style="width:76px;">START<br>TIME</th>
        <th class="th-vert" style="width:76px;">END<br>TIME</th>
        <th class="th-vert" style="width:74px;">TOTAL<br>TIME</th>
        <th class="th-vert" style="width:46px;">DEV.</th>
        <th class="th-vert" style="width:58px;">COMP.<br>%</th>
        <th class="th-vert" style="width:52px;">OFF-<br>ROUTE<br>COLL.</th>
        <th class="th-vert" style="width:52px;">STOCK<br>AVAIL.</th>
        <th class="th-vert" style="width:50px;">PEND.<br>AR</th>
        <th class="th-vert" style="width:52px;">STORE<br>CLOSED</th>
        <th class="th-vert" style="width:52px;">NOT<br>VISITED</th>
      </tr>
    </thead>
    <tbody>
      {"".join(body_html)}
      <tr class="grand-total">
        <td class="col-dse">NEYYATTINKARA TOTAL</td>
        <td class="num">{grand["plan"]}</td><td class="num">{grand["visited"]}</td>
        <td class="num">{grand["prod"]}</td><td class="num">{grand["prod_pct"]:.2f}%</td>
        <td class="num ts-tot">{grand["total_stores"]}</td>
        <td class="num ord">{grand["order_lakhs"]:.2f}</td>
        <td class="tm" style="color:#CFD8C9;">—</td><td class="tm" style="color:#CFD8C9;">—</td><td class="tm" style="color:#CFD8C9;">—</td>
        <td class="num">{grand["dev"]}</td><td class="num">{grand["comp_pct"]:.2f}%</td>
        <td class="num">{grand["orc"]}</td><td class="num">{grand["stk"]}</td>
        <td class="num">{grand["par"]}</td><td class="num">{grand["scl"]}</td>
        <td class="num">{grand["not_vis"]}</td>
      </tr>
    </tbody>
  </table>
  <table class="footer">
    <tr>
      <td>Source: <b>{GPS_TABLE}</b> &times; <b>{DRCP_TABLE}</b> &nbsp;|&nbsp; Total Stores: on/off-route with Order Value &gt; 0 &nbsp;|&nbsp; Start Time excludes deviations</td>
      <td style="text-align:right;">PROD %:&nbsp;<span class="sw" style="background:#6B9E44;"></span>&ge;70%&nbsp;&nbsp;<span class="sw" style="background:#C97D2E;"></span>45–69%&nbsp;&nbsp;<span class="sw" style="background:#B83B3B;"></span>&lt;45%</td>
    </tr>
  </table>
</div>
</body>
</html>"""


DASHBOARD_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sabari CCR — GPS &amp; Productivity Report (__REPORT_DATE__)</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="">
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; background: #F4F1EA; color: #1F2421; padding: 12px; line-height: 1.35; }
  .card { max-width: 1560px; margin: 0 auto; background: #FFFFFF; border: 2px solid #22382B; box-shadow: 0 3px 0 #22382B; }
  .header { background: #22382B; color: #F8F5EE; padding: 12px 18px; border-bottom: 3px solid #8C2D2D; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
  .hdr-left { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .badge-branch { background: #8C2D2D; color: #FFFDF8; font-weight: 700; font-size: 14.5px; letter-spacing: 0.7px; padding: 5px 12px; border: 1px solid #C89B6E; }
  .title-text { font-size: 15.5px; font-weight: 700; }
  .sub-text { font-size: 11px; color: #D2DCCE; margin-top: 2px; }
  .date-wrap { text-align: right; }
  .date-box { display: inline-block; background: #C97D2E; color: #FFFFFF; font-weight: 700; font-size: 13.5px; padding: 4px 13px; border: 1px solid #F3D5A5; letter-spacing: 0.5px; }
  .updated-txt { font-size: 10px; color: #CFD8C9; margin-top: 3px; }
  .tabs-bar { display: flex; align-items: center; gap: 4px; background: #1A2B21; padding: 6px 14px 0; border-bottom: 2px solid #8C2D2D; flex-wrap: wrap; }
  .tab-btn { appearance: none; border: 1px solid #3C5446; border-bottom: none; background: #283F32; color: #D2DCCE; font-size: 12.5px; font-weight: 700; padding: 9px 16px; border-radius: 5px 5px 0 0; cursor: pointer; display: inline-flex; align-items: center; gap: 7px; }
  .tab-btn:hover { background: #345241; color: #FFFFFF; }
  .tab-btn.active { background: #F9F7F1; color: #1F3528; border-color: #8C2D2D; position: relative; top: 2px; padding-bottom: 11px; }
  .tab-count { background: #C97D2E; color: #FFFFFF; font-size: 10px; padding: 1px 7px; border-radius: 10px; font-weight: 700; }
  .tab-btn.active .tab-count { background: #22382B; color: #F7D488; }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  .filters-bar { background: #F9F7F1; border-bottom: 1px solid #C6BEAA; padding: 10px 14px; display: flex; flex-wrap: wrap; gap: 9px; align-items: flex-end; }
  .f-group { display: flex; flex-direction: column; min-width: 132px; flex: 1 1 142px; }
  .f-group.f-wide { flex: 1.4 1 185px; }
  .f-group label { font-size: 9.5px; font-weight: 700; color: #445047; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 3px; }
  .f-group select, .f-group input { height: 33px; border: 1px solid #9FB098; border-radius: 3px; padding: 4px 8px; font-size: 12px; background: #FFFFFF; color: #1F2421; }
  .f-group select:focus, .f-group input:focus { outline: 2px solid #6B9E44; border-color: #496F2C; }
  .f-actions { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .btn { height: 33px; padding: 0 11px; border: 1px solid #22382B; background: #22382B; color: #FFFDF8; font-size: 11px; font-weight: 700; border-radius: 3px; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
  .btn:hover { background: #304E3C; }
  .btn-sec { background: #EAE5D8; color: #22382B; border-color: #9A927E; }
  .btn-amber { background: #C97D2E; color: #FFFFFF; border-color: #9E5E1C; }
  .btn-sm { height: 28px; padding: 0 9px; font-size: 11px; }
  .btn-group { display: inline-flex; border: 1px solid #9A927E; border-radius: 3px; overflow: hidden; }
  .btn-group button { height: 33px; border: none; border-right: 1px solid #9A927E; background: #EAE5D8; color: #22382B; font-size: 11px; font-weight: 700; padding: 0 10px; cursor: pointer; }
  .btn-group button:last-child { border-right: none; }
  .btn-group button.active { background: #22382B; color: #FFFFFF; }
  .kpi-strip { display: grid; grid-template-columns: repeat(9, minmax(85px, 1fr)); background: #EAE5D8; border-bottom: 2px solid #22382B; }
  .kpi-strip.kpi-store { grid-template-columns: repeat(8, minmax(95px, 1fr)); }
  .kpi-cell { text-align: center; padding: 9px 6px; border-right: 1px solid #C6BEAA; }
  .kpi-cell:last-child { border-right: none; }
  .kpi-label { font-size: 9px; font-weight: 700; color: #4D534B; letter-spacing: 0.45px; text-transform: uppercase; }
  .kpi-val { font-size: 17.5px; font-weight: 700; color: #1F3528; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .kpi-sub { font-size: 9.5px; color: #5C5546; margin-top: 1px; font-variant-numeric: tabular-nums; }
  .kpi-val.accent { color: #8C2D2D; }
  .kpi-val.ts-accent { color: #15803D; }
  .kpi-val.blue-accent { color: #1D4ED8; }
  .kpi-val.red-accent { color: #B91C1C; }
  .table-wrap { overflow-x: auto; }
  .report-tbl { width: 100%; min-width: 1260px; border-collapse: collapse; font-size: 11.5px; }
  .report-tbl th { background: #6B9E44; color: #FFFFFF; font-weight: 700; border: 1px solid #496F2C; padding: 7px 4px; text-align: center; font-size: 9.5px; line-height: 1.25; }
  .report-tbl th.th-dse { text-align: left; padding: 8px 10px; font-size: 11px; width: 245px; background: #558234; }
  .report-tbl th.th-ts { background: #4F7D30; }
  .branch-banner td { background: #2C4637; color: #F7F2E7; font-weight: 700; font-size: 11.5px; padding: 6px 12px; border: 1px solid #1C2E23; }
  .stl-banner td { background: #E8E1D0; color: #22382B; font-weight: 700; font-size: 11px; padding: 5px 10px; border: 1px solid #B9B09A; border-left: 4px solid #8C2D2D; }
  .sq-maroon { display: inline-block; width: 7px; height: 7px; background: #8C2D2D; vertical-align: middle; margin-right: 5px; }
  .meta-tag { font-weight: 400; font-size: 10px; color: #5C5546; margin-left: 6px; }
  .data-row td { border: 1px solid #C8D2BC; padding: 6px 4px; white-space: nowrap; background: #FFFFFF; font-variant-numeric: tabular-nums; }
  .data-row.row-alt td { background: #F6F9F2; }
  .data-row:hover td { background: #EAF2DE; }
  td.col-dse { text-align: left; padding-left: 10px !important; font-weight: 600; }
  .dse-line { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .dse-map-link { border: 1px solid #9EC78C; background: #EEF6E8; color: #205218; font-size: 9.5px; font-weight: 700; padding: 2px 6px; border-radius: 3px; cursor: pointer; white-space: nowrap; }
  .dse-map-link:hover { background: #16A34A; color: #FFFFFF; border-color: #15803D; }
  .dse-sub { display: block; font-weight: 400; font-size: 9.5px; color: #656E66; }
  td.col-ts { background: #EFF5E8; color: #1E4620; font-weight: 700; }
  td.col-ts-sub { background: #D2E3BF; color: #173311; font-weight: 700; }
  td.num { text-align: center; }
  td.ord { font-weight: 700; color: #1C4B33; }
  td.tm { text-align: center; font-size: 10.5px; color: #363C35; }
  .pill { display: inline-block; padding: 2px 6px; font-weight: 700; font-size: 10px; border-radius: 2px; min-width: 38px; text-align: center; }
  .pill-good { background: #D9ECD0; color: #205218; border: 1px solid #9EC78C; }
  .pill-warn { background: #FAE8C6; color: #7C4B00; border: 1px solid #E3BE78; }
  .pill-low  { background: #F5D5D2; color: #8A1E1E; border: 1px solid #D99B95; }
  .st-pill { display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 10px; font-size: 9.5px; font-weight: 700; white-space: nowrap; }
  .st-C { background: #DCFCE7; color: #166534; border: 1px solid #86EFAC; }
  .st-N { background: #FEE2E2; color: #991B1B; border: 1px solid #FCA5A5; }
  .st-O { background: #DBEAFE; color: #1E40AF; border: 1px solid #93C5FD; }
  .gps-pill { display: inline-block; padding: 1px 5px; border-radius: 3px; font-size: 9px; font-weight: 700; }
  .gps-V { background: #E6F4EA; color: #137333; border: 1px solid #A8DAB5; }
  .gps-D { background: #FEF3C7; color: #92400E; border: 1px solid #FCD34D; }
  .gps-N { background: #F3F4F6; color: #6B7280; border: 1px solid #D1D5DB; }
  .flag-warn { background: #FFF0D4 !important; color: #874E00; font-weight: 700; }
  .flag-bad  { background: #FADAD7 !important; color: #8A1E1E; font-weight: 700; }
  .stl-subtotal td { background: #DFEBD2; border: 1px solid #8FA876; padding: 5px 4px; font-weight: 700; font-size: 10.5px; color: #1C3116; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .grand-total td { background: #22382B; color: #FFFFFF; border: 1px solid #16241B; border-top: 3px double #C97D2E; padding: 8px 4px; font-weight: 700; font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .grand-total td.col-dse { color: #FFF5E1; }
  .grand-total td.ord { color: #F7D488; }
  .grand-total td.ts-tot { color: #C5E8A8; }
  .empty-state { text-align: center; padding: 36px 16px; color: #5C5546; font-size: 13px; }
  .s-workspace { display: flex; flex-direction: column; }
  .s-workspace.mode-map .store-table-section { display: none; }
  .s-workspace.mode-table .map-section { display: none; }
  .map-section { border-bottom: 2px solid #22382B; background: #EFECE3; }
  .map-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: #E7E2D4; border-bottom: 1px solid #C6BEAA; }
  .legend-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .leg-chip { display: inline-flex; align-items: center; gap: 5px; background: #FFFFFF; border: 1px solid #C6BEAA; border-radius: 16px; padding: 3px 9px; font-size: 11px; font-weight: 700; color: #1F2421; cursor: pointer; user-select: none; }
  .leg-chip.active { box-shadow: inset 0 0 0 1.5px #22382B; background: #F0F5EA; }
  .leg-dot { width: 11px; height: 11px; border-radius: 50%; border: 2px solid #FFFFFF; box-shadow: 0 0 0 1px rgba(0,0,0,0.28); display: inline-block; }
  .leg-dot.c-green { background: #16A34A; }
  .leg-dot.c-red { background: #DC2626; }
  .leg-dot.c-blue { background: #2563EB; }
  .leg-dot.c-drcp { background: #F59E0B; border: 1.5px dashed #78350F; box-shadow: none; }
  .map-opts { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; font-size: 11px; font-weight: 600; color: #2F3A32; }
  .map-opts label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; }
  .map-opts select { height: 28px; font-size: 11px; border: 1px solid #9FB098; border-radius: 3px; background: #FFFFFF; padding: 2px 5px; }
  .map-container-wrap { position: relative; width: 100%; height: 500px; background: #DDE5DC; }
  .s-workspace.mode-map .map-container-wrap { height: 640px; }
  #route-map { width: 100%; height: 100%; z-index: 1; }
  .map-float-badge { position: absolute; top: 10px; right: 10px; z-index: 500; background: rgba(34,56,43,0.92); color: #F8F5EE; padding: 6px 10px; border-radius: 4px; font-size: 11px; font-weight: 600; border: 1px solid #C89B6E; pointer-events: none; max-width: 340px; }
  .map-float-notice { position: absolute; inset: 0; z-index: 600; display: none; align-items: center; justify-content: center; background: rgba(244,241,234,0.88); text-align: center; padding: 20px; font-size: 13px; color: #22382B; font-weight: 600; }
  .map-float-notice.show { display: flex; }
  .map-inline-legend { background: rgba(255,255,255,0.94); border: 1.5px solid #22382B; border-radius: 5px; padding: 6px 9px; font-size: 10.5px; line-height: 1.55; color: #1F2421; box-shadow: 0 2px 6px rgba(0,0,0,0.16); }
  .map-inline-legend .lg-row { display: flex; align-items: center; gap: 6px; white-space: nowrap; }
  .playback-bar { background: #1F3327; color: #F8F5EE; padding: 9px 12px; display: flex; flex-wrap: wrap; align-items: center; gap: 10px; border-top: 2px solid #C97D2E; }
  .pb-btns { display: flex; align-items: center; gap: 5px; }
  .pb-btn { height: 32px; min-width: 34px; padding: 0 10px; border-radius: 4px; border: 1px solid #4F6E5B; background: #2D4938; color: #FFFFFF; font-size: 12px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 5px; }
  .pb-btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .pb-btn.pb-play { background: #C97D2E; border-color: #F3D5A5; min-width: 86px; }
  .pb-btn.pb-play.playing { background: #DC2626; border-color: #FECACA; }
  .pb-slider-wrap { flex: 1 1 220px; display: flex; flex-direction: column; gap: 2px; min-width: 180px; }
  .pb-slider { width: 100%; accent-color: #C97D2E; cursor: pointer; }
  .pb-status-line { font-size: 10.5px; color: #DFE8DC; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .pb-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 11px; color: #F8F5EE; font-variant-numeric: tabular-nums; }
  .pb-speed { height: 30px; background: #2D4938; color: #FFFFFF; border: 1px solid #4F6E5B; border-radius: 4px; padding: 0 6px; font-size: 11px; font-weight: 700; }
  .pb-follow { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; cursor: pointer; white-space: nowrap; }
  .pb-pill { background: #2C4637; border: 1px solid #4E6F5A; border-radius: 4px; padding: 3px 8px; }
  .pb-pill b { color: #F7D488; }
  .seq-pin-wrap { background: transparent; border: none; }
  .seq-pin { width: 26px; height: 26px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 11px; font-weight: 800; color: #FFFFFF; border: 2.5px solid #FFFFFF; box-shadow: 0 2px 5px rgba(0,0,0,0.42); position: relative; transition: transform 0.18s; }
  .seq-pin.p-C { background: #16A34A; }
  .seq-pin.p-N { background: #DC2626; }
  .seq-pin.p-O { background: #2563EB; border-radius: 6px; }
  .seq-pin.has-order::after { content: ""; position: absolute; top: -3px; right: -3px; width: 9px; height: 9px; border-radius: 50%; background: #F59E0B; border: 1.5px solid #FFFFFF; }
  .seq-pin.is-drcp { box-shadow: 0 0 0 2.2px #F59E0B, 0 2px 5px rgba(0,0,0,0.42); }
  .seq-pin.active-stop { transform: scale(1.38); box-shadow: 0 0 0 4px rgba(245,158,11,0.75), 0 3px 10px rgba(0,0,0,0.5); }
  .ord-tag { position: absolute; left: 50%; top: 27px; transform: translateX(-50%); background: #1F3528; color: #F7D488; font-size: 9px; font-weight: 700; padding: 1px 4px; border-radius: 3px; white-space: nowrap; box-shadow: 0 1px 3px rgba(0,0,0,0.35); border: 1px solid #C97D2E; pointer-events: none; }
  .route-arrow-wrap { background: transparent; border: none; pointer-events: none; }
  .route-arrow { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 10px solid #166534; filter: drop-shadow(0 1px 1px rgba(255,255,255,0.9)); }
  .rider-marker-wrap { background: transparent; border: none; }
  .rider-anchor { position: relative; width: 52px; height: 52px; display: flex; align-items: center; justify-content: center; }
  .rider-pulse { position: absolute; width: 42px; height: 42px; border-radius: 50%; background: rgba(22,163,74,0.28); border: 2px solid rgba(22,163,74,0.75); animation: riderPulse 1.5s ease-out infinite; }
  .rider-anchor.paused .rider-pulse { animation: none; opacity: 0.45; }
  .rider-flip { position: relative; z-index: 2; width: 48px; height: 40px; }
  .rider-anchor.moving .rider-bob { animation: riderBob 0.28s ease-in-out infinite alternate; }
  .rider-hud { position: absolute; bottom: 52px; left: 50%; transform: translateX(-50%); background: #1F3528; color: #FFFFFF; font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 12px; white-space: nowrap; border: 1.5px solid #F7D488; box-shadow: 0 2px 6px rgba(0,0,0,0.4); pointer-events: none; z-index: 5; }
  .rider-hud .rh-ord { color: #F7D488; }
  @keyframes riderPulse { 0% { transform: scale(0.65); opacity: 0.9; } 100% { transform: scale(1.65); opacity: 0; } }
  @keyframes riderBob { from { transform: translateY(0px); } to { transform: translateY(-2.5px); } }
  .sp-card { min-width: 245px; font-size: 11.5px; line-height: 1.4; color: #1F2421; }
  .sp-hdr { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 4px; }
  .sp-title { font-size: 12.5px; font-weight: 700; color: #1F3528; margin-bottom: 2px; }
  .sp-sub { font-size: 10px; color: #5C5546; margin-bottom: 6px; }
  .sp-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 3px 8px; font-size: 10.5px; background: #F7F5EF; border: 1px solid #DDD6C4; padding: 6px; border-radius: 4px; margin-bottom: 6px; }
  .sp-grid span b { color: #1F3528; }
  .sp-rem { font-size: 10px; color: #4A4A42; background: #FFF8E6; border-left: 3px solid #C97D2E; padding: 3px 6px; margin-bottom: 6px; }
  .sp-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .sp-link { font-size: 10.5px; font-weight: 700; text-decoration: none; padding: 3px 8px; border-radius: 3px; border: 1px solid #22382B; color: #22382B; background: #EAE5D8; cursor: pointer; }
  .sp-link.sp-play { background: #C97D2E; color: #FFFFFF; border-color: #9E5E1C; }
  .store-table-hdr { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 12px; background: #F9F7F1; border-bottom: 1px solid #C6BEAA; }
  .st-left { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 11.5px; font-weight: 700; color: #22382B; }
  .st-right { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; position: relative; }
  .col-preset { height: 28px; border: 1px solid #9FB098; border-radius: 3px; font-size: 11px; padding: 2px 6px; background: #FFFFFF; }
  .col-picker-pop { position: absolute; right: 0; top: 34px; z-index: 700; background: #FFFFFF; border: 1.5px solid #22382B; border-radius: 4px; box-shadow: 0 4px 12px rgba(0,0,0,0.2); padding: 8px 10px; display: none; min-width: 210px; max-height: 280px; overflow-y: auto; }
  .col-picker-pop.show { display: block; }
  .col-picker-pop label { display: flex; align-items: center; gap: 6px; font-size: 11px; padding: 2px 0; cursor: pointer; }
  .store-tbl { width: 100%; border-collapse: collapse; font-size: 11px; }
  .store-tbl th { background: #558234; color: #FFFFFF; font-weight: 700; border: 1px solid #3D5F24; padding: 7px 6px; text-align: center; font-size: 9.5px; white-space: nowrap; cursor: pointer; user-select: none; position: sticky; top: 0; z-index: 10; }
  .store-tbl th:hover { background: #466B2B; }
  .store-tbl th .sa { opacity: 0.6; font-size: 8.5px; margin-left: 3px; }
  .store-tbl td { border: 1px solid #D3DBC9; padding: 5px 6px; white-space: nowrap; font-variant-numeric: tabular-nums; background: #FFFFFF; }
  .store-tbl tr.row-alt td { background: #F7FAF3; }
  .store-tbl tr.store-row { cursor: pointer; }
  .store-tbl tr.store-row:hover td { background: #EAF2DE; }
  .store-tbl tr.store-row.sel-row td { background: #FEF3C7 !important; }
  .store-tbl td.tl { text-align: left; }
  .store-tbl td.tr { text-align: right; }
  .store-tbl td.tc { text-align: center; }
  .store-tbl-scroll { max-height: 520px; overflow: auto; }
  .seq-badge { display: inline-flex; width: 22px; height: 22px; border-radius: 50%; align-items: center; justify-content: center; font-size: 10px; font-weight: 800; color: #FFFFFF; }
  .seq-badge.b-C { background: #16A34A; }
  .seq-badge.b-O { background: #2563EB; border-radius: 5px; }
  .seq-badge.b-N { background: #DC2626; }
  .pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: #F2EEE4; border-top: 1px solid #C6BEAA; font-size: 11px; }
  .footer { background: #ECE7DA; border-top: 1px solid #C6BEAA; padding: 7px 14px; font-size: 10px; color: #4E493E; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }
  .sw { display: inline-block; width: 8px; height: 8px; vertical-align: middle; margin-right: 3px; margin-bottom: 1px; border: 1px solid rgba(0,0,0,0.25); }
  @media (max-width: 960px) {
    body { padding: 6px; }
    .kpi-strip, .kpi-strip.kpi-store { grid-template-columns: repeat(2, 1fr); }
    .kpi-cell { border-bottom: 1px solid #C6BEAA; }
    .map-container-wrap { height: 420px; }
    .pb-meta { width: 100%; }
  }
  @media print {
    @page { size: A4 landscape; margin: 7mm; }
    body { background: #FFFFFF; padding: 0; }
    .tabs-bar, .filters-bar, .f-actions, .playback-bar, .map-toolbar, .st-right, .pager, .dse-map-link { display: none !important; }
    .card { box-shadow: none; border-width: 1px; max-width: 100%; }
    .report-tbl { min-width: 0; font-size: 8.5px; }
    .store-tbl-scroll { max-height: none; overflow: visible; }
    .store-tbl { font-size: 8px; }
  }
</style>
</head>
<body>
<div class="card">
  <div class="header">
    <div class="hdr-left">
      <span class="badge-branch" id="branch-badge">ALL_CCR</span>
      <div>
        <div class="title-text" id="report-title">GPS &amp; Productivity Daily Summary</div>
        <div class="sub-text">Sabari Distribution Pvt. Ltd. &nbsp;|&nbsp; Interactive Filter View (Branch / STL / Store Route Map)</div>
      </div>
    </div>
    <div class="date-wrap">
      <div class="date-box">__REPORT_DATE__</div>
      <div class="updated-txt">Updated: __UPDATED_IST__ IST</div>
    </div>
  </div>

  <div class="tabs-bar" role="tablist">
    <button type="button" class="tab-btn active" id="tab-btn-summary" role="tab" aria-selected="true">
      &#128202; DSE Summary <span class="tab-count" id="cnt-dse-tab">0</span>
    </button>
    <button type="button" class="tab-btn" id="tab-btn-stores" role="tab" aria-selected="false">
      &#128506; Store-Wise &amp; Route Map <span class="tab-count" id="cnt-store-tab">0</span>
    </button>
  </div>

  <div class="tab-panel active" id="panel-summary">
    <div class="filters-bar">
      <div class="f-group"><label for="f-branch">Branch</label><select id="f-branch"></select></div>
      <div class="f-group"><label for="f-stl">STL</label><select id="f-stl"></select></div>
      <div class="f-group f-wide"><label for="f-search">Search DSE</label><input type="text" id="f-search" placeholder="Type DSE name or code..."></div>
      <div class="f-actions">
        <button type="button" class="btn btn-sec" id="btn-reset">Reset</button>
        <button type="button" class="btn" id="btn-csv">Export CSV</button>
        <button type="button" class="btn btn-sec" id="btn-print">Print PDF</button>
      </div>
    </div>
    <div class="kpi-strip" id="kpi-strip"></div>
    <div class="table-wrap">
      <table class="report-tbl">
        <thead>
          <tr>
            <th class="th-dse">DSE Name</th>
            <th style="width:48px;">PLAN</th><th style="width:54px;">VISITED</th>
            <th style="width:48px;">PROD</th><th style="width:60px;">PROD %</th>
            <th class="th-ts" style="width:60px;">TOTAL<br>STORES</th>
            <th style="width:62px;">ORDER<br>(&#8377; L)</th>
            <th style="width:82px;">START<br>TIME</th><th style="width:82px;">END<br>TIME</th>
            <th style="width:76px;">TOTAL<br>TIME</th><th style="width:48px;">DEV.</th>
            <th style="width:60px;">COMP.<br>%</th><th style="width:56px;">OFF-<br>ROUTE<br>COLL.</th>
            <th style="width:54px;">STOCK<br>AVAIL.</th><th style="width:52px;">PEND.<br>AR</th>
            <th style="width:54px;">STORE<br>CLOSED</th><th style="width:54px;">NOT<br>VISITED</th>
          </tr>
        </thead>
        <tbody id="tbl-body"></tbody>
      </table>
    </div>
  </div>

  <div class="tab-panel" id="panel-stores">
    <div class="filters-bar">
      <div class="f-group"><label for="sf-branch">Branch</label><select id="sf-branch"></select></div>
      <div class="f-group"><label for="sf-stl">STL</label><select id="sf-stl"></select></div>
      <div class="f-group"><label for="sf-dse">DSE (Select for Route Play)</label><select id="sf-dse"></select></div>
      <div class="f-group"><label for="sf-route">Route</label><select id="sf-route"></select></div>
      <div class="f-group"><label for="sf-status">Store Status</label>
        <select id="sf-status">
          <option value="">All Status</option>
          <option value="C">On-Route Covered</option>
          <option value="N">Not Covered (On-Route)</option>
          <option value="O">Off-Route</option>
        </select>
      </div>
      <div class="f-group"><label for="sf-order">Order / Activity</label>
        <select id="sf-order">
          <option value="">All Stores</option>
          <option value="ord_pos">Order Value &gt; &#8377;0</option>
          <option value="ord_zero">Zero Order</option>
          <option value="prod_yes">Productive = Yes</option>
          <option value="prod_no">Non-Productive</option>
          <option value="dev_yes">Deviation = Yes</option>
          <option value="gps_drcp">GPS from DRCP</option>
          <option value="gps_none">Missing GPS</option>
        </select>
      </div>
      <div class="f-group f-wide"><label for="sf-search">Search Store / Code / Reason</label><input type="text" id="sf-search" placeholder="Store, code, phone, reason..."></div>
      <div class="f-actions">
        <div class="btn-group" title="Layout">
          <button type="button" id="vm-split" class="active">Split</button>
          <button type="button" id="vm-map">Map</button>
          <button type="button" id="vm-table">Table</button>
        </div>
        <button type="button" class="btn btn-sec" id="sf-reset">Reset</button>
        <button type="button" class="btn" id="sf-export-csv">Export CSV</button>
        <button type="button" class="btn btn-amber" id="sf-export-kml">Export KML</button>
        <button type="button" class="btn btn-sec" id="sf-print">Print</button>
      </div>
    </div>

    <div class="kpi-strip kpi-store" id="store-kpi-strip"></div>

    <div class="s-workspace mode-split" id="s-workspace">
      <div class="map-section">
        <div class="map-toolbar">
          <div class="legend-row" id="legend-row">
            <span class="leg-chip" data-st="C" title="Click to filter On-Route Covered"><span class="leg-dot c-green"></span>On-Route Covered <b id="lg-c">0</b></span>
            <span class="leg-chip" data-st="N" title="Click to filter Not Covered"><span class="leg-dot c-red"></span>Not Covered <b id="lg-n">0</b></span>
            <span class="leg-chip" data-st="O" title="Click to filter Off-Route"><span class="leg-dot c-blue"></span>Off-Route <b id="lg-o">0</b></span>
            <span class="leg-chip" style="cursor:default;" title="Amber ring = GPS fallback from daily_drcp_report"><span class="leg-dot c-drcp"></span>DRCP GPS <b id="lg-d">0</b></span>
          </div>
          <div class="map-opts">
            <label><input type="checkbox" id="opt-seq" checked>Seq #</label>
            <label><input type="checkbox" id="opt-ord" checked>Order &#8377;</label>
            <label><input type="checkbox" id="opt-arrows" checked>Arrows</label>
            <select id="opt-basemap" title="Map Style">
              <option value="osm">Street (OSM)</option>
              <option value="light">Light (Carto)</option>
              <option value="sat">Satellite (Esri)</option>
            </select>
            <button type="button" class="btn btn-sec btn-sm" id="btn-road-osrm" title="Snap route to roads via OSRM (single DSE)">&#128739; Road Route</button>
            <button type="button" class="btn btn-sec btn-sm" id="btn-fit-map">Fit View</button>
          </div>
        </div>

        <div class="map-container-wrap">
          <div id="route-map"></div>
          <div class="map-float-badge" id="map-route-badge">Select a DSE to draw sequence path &amp; ride animation</div>
          <div class="map-float-notice" id="map-notice"></div>
        </div>

        <div class="playback-bar">
          <div class="pb-btns">
            <button type="button" class="pb-btn" id="pb-restart" title="Restart">&#9198;</button>
            <button type="button" class="pb-btn" id="pb-prev" title="Previous Stop">&#9664;</button>
            <button type="button" class="pb-btn pb-play" id="pb-play" title="Play / Pause DSE covering route">&#9654; Play</button>
            <button type="button" class="pb-btn" id="pb-next" title="Next Stop">&#9654;|</button>
          </div>
          <div class="pb-slider-wrap">
            <input type="range" class="pb-slider" id="pb-slider" min="0" max="0" value="0" step="1">
            <div class="pb-status-line" id="pb-status-line">Pick a DSE above and press Play to animate store coverage</div>
          </div>
          <div class="pb-meta">
            <span class="pb-pill">Stop: <b id="pb-stop-cnt">0/0</b></span>
            <span class="pb-pill">Dist: <b id="pb-dist-km">0.0 / 0.0 km</b></span>
            <span class="pb-pill">Order: <b id="pb-order-val">&#8377;0</b></span>
            <select class="pb-speed" id="pb-speed" title="Playback Speed">
              <option value="0.5">0.5x</option>
              <option value="1" selected>1x</option>
              <option value="2">2x</option>
              <option value="4">4x</option>
              <option value="8">8x</option>
            </select>
            <label class="pb-follow"><input type="checkbox" id="pb-follow" checked>Follow</label>
          </div>
        </div>
      </div>

      <div class="store-table-section">
        <div class="store-table-hdr">
          <div class="st-left">
            <span>Store-Wise Details</span>
            <span class="meta-tag" id="st-showing-info">(0 rows)</span>
            <span class="meta-tag" style="color:#15803D;">Click any row to locate on map</span>
          </div>
          <div class="st-right">
            <select class="col-preset" id="col-preset" title="Column View">
              <option value="all">All Details</option>
              <option value="core">Core View</option>
              <option value="gps">Timing &amp; GPS</option>
              <option value="comp">Order &amp; Compliance</option>
            </select>
            <button type="button" class="btn btn-sec btn-sm" id="btn-col-picker">&#9881; Columns</button>
            <div class="col-picker-pop" id="col-picker-pop"></div>
          </div>
        </div>
        <div class="store-tbl-scroll">
          <table class="store-tbl">
            <thead id="store-thead"></thead>
            <tbody id="store-tbody"></tbody>
          </table>
        </div>
        <div class="pager">
          <div id="pager-info">Page 1 of 1</div>
          <div class="f-actions">
            <label style="font-size:11px;display:inline-flex;align-items:center;gap:4px;">Rows:
              <select id="pager-size" style="height:26px;font-size:11px;border:1px solid #9FB098;border-radius:3px;">
                <option value="100" selected>100</option>
                <option value="250">250</option>
                <option value="0">All</option>
              </select>
            </label>
            <button type="button" class="btn btn-sec btn-sm" id="pg-prev">Prev</button>
            <button type="button" class="btn btn-sec btn-sm" id="pg-next">Next</button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="footer">
    <span>Source: <b>gps_productivity_report</b> &times; <b>daily_drcp_report</b> &nbsp;|&nbsp; Total Stores: on/off-route with Order Value &gt; 0 &nbsp;|&nbsp; Missing visit GPS falls back to DRCP coordinates</span>
    <span>PROD %:&nbsp;<span class="sw" style="background:#6B9E44;"></span>&ge;70%&nbsp;&nbsp;<span class="sw" style="background:#C97D2E;"></span>45–69%&nbsp;&nbsp;<span class="sw" style="background:#B83B3B;"></span>&lt;45%</span>
  </div>
</div>

<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
<script>
const REPORT_DATA = __REPORT_DATA_JSON__;
const REPORT_META = __REPORT_META_JSON__;
const STORE_ROWS  = __STORE_ROWS_JSON__;

const STORES = STORE_ROWS.map((a, idx) => ({
  id: idx,
  branch: a[0], stl: a[1], dse_code: a[2], dse: a[3], route: a[4], seq: a[5],
  ret_code: a[6], ret_name: a[7], contact1: a[8], contact2: a[9],
  channel: a[10], sub_channel: a[11], status: a[12], on_route: a[13],
  start_str: a[14], end_str: a[15], intime_str: a[16],
  intime_sec: a[17], start_sec: a[18], gap_sec: a[19],
  leg_km: a[20], dist_m: a[21], order_val: a[22], prod: a[23], reason: a[24],
  lat: a[25], lng: a[26], gps_src: a[27], dev: a[28], dev_m: a[29], dev_reason: a[30],
  in_mkt: a[31], day_start: a[32], p1m: a[33], p3m: a[34], ipdp: a[35], remarks: a[36]
}));

const esc = s => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const sanitizeTel = s => String(s || "").replace(/[^0-9+]/g, "");
const fmtINR = v => { const n = Number(v) || 0; return "\u20B9" + n.toLocaleString("en-IN", { maximumFractionDigits: n % 1 === 0 ? 0 : 2 }); };
const fmtCompactINR = v => { const n = Number(v) || 0; if (n >= 100000) return "\u20B9" + (n / 100000).toFixed(2) + "L"; if (n >= 1000) return "\u20B9" + (n / 1000).toFixed(1) + "K"; return "\u20B9" + Math.round(n); };
const fmtDurHMS = sec => { if (sec == null || sec < 0) return "\u2014"; sec = Math.floor(sec); const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60; return h > 0 ? `${h}h ${String(m).padStart(2,"0")}m ${String(s).padStart(2,"0")}s` : `${m}m ${String(s).padStart(2,"0")}s`; };
const fmtGap = sec => { if (sec == null || sec < 0) return "\u2014"; if (sec < 60) return `${Math.round(sec)}s`; const m = Math.round(sec / 60); return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m} min`; };
const uniqueSorted = arr => Array.from(new Set(arr.filter(Boolean))).sort((a, b) => a === "UNASSIGNED" ? 1 : b === "UNASSIGNED" ? -1 : a.localeCompare(b));
const fillSelect = (el, allLbl, vals) => { const prev = el.value; el.innerHTML = `<option value="">${esc(allLbl)}</option>` + vals.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join(""); el.value = (prev && vals.includes(prev)) ? prev : ""; };
const haversineKm = (a, b) => { const R = 6371, rad = Math.PI / 180; const p1 = a[0] * rad, p2 = b[0] * rad, dp = (b[0] - a[0]) * rad, dl = (b[1] - a[1]) * rad; const s = Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2; return 2 * R * Math.asin(Math.sqrt(Math.min(1, Math.max(0, s)))); };
const statusLabel = st => st === "C" ? "On-Route Covered" : (st === "N" ? "Not Covered" : "Off-Route");
const gpsLabel = gs => gs === "V" ? "Visit GPS" : (gs === "D" ? "DRCP GPS" : "No GPS");

// TAB 1: DSE SUMMARY
const selBranch = document.getElementById("f-branch"), selSTL = document.getElementById("f-stl"), inpSearch = document.getElementById("f-search"), kpiStrip = document.getElementById("kpi-strip"), tblBody = document.getElementById("tbl-body");
document.getElementById("cnt-dse-tab").textContent = REPORT_DATA.length;
document.getElementById("cnt-store-tab").textContent = STORES.length;

function filterSummary(skip) {
  const b = skip === "branch" ? "" : selBranch.value, t = skip === "stl" ? "" : selSTL.value, q = inpSearch.value.trim().toLowerCase();
  return REPORT_DATA.filter(r => (!b || r.branch === b) && (!t || r.stl === t) && (!q || r.dse.toLowerCase().includes(q) || (r.dse_code || "").toLowerCase().includes(q)));
}
function refreshSummaryOptions() {
  fillSelect(selBranch, "All Branches", uniqueSorted(REPORT_DATA.map(r => r.branch)));
  fillSelect(selSTL, "All STL", uniqueSorted(filterSummary("stl").map(r => r.stl)));
}
function agg(rows) {
  const o = { plan:0, visited:0, prod:0, total_stores:0, order_raw:0, dev:0, orc:0, stk:0, par:0, scl:0, not_vis:0 };
  for (const r of rows) { o.plan += r.plan; o.visited += r.visited; o.prod += r.prod; o.total_stores += r.total_stores; o.order_raw += r.order_raw; o.dev += r.dev; o.orc += r.orc; o.stk += r.stk; o.par += r.par; o.scl += r.scl; o.not_vis += r.not_vis; }
  o.prod_pct = o.plan ? (o.prod / o.plan * 100) : 0; o.comp_pct = o.plan ? ((o.plan - o.dev) / o.plan * 100) : 0; o.order_lakhs = o.order_raw / 100000;
  return o;
}
const pillCls = (p, g, w) => p >= g ? "pill-good" : (p >= w ? "pill-warn" : "pill-low");

function renderSummary() {
  const rows = filterSummary(""), g = agg(rows), bSel = selBranch.value;
  document.getElementById("branch-badge").textContent = bSel ? bSel.toUpperCase().slice(0, 6) + "_CCR" : "ALL_CCR";
  document.getElementById("report-title").textContent = "GPS & Productivity Daily Summary \u2014 " + (bSel || "All Branches");
  kpiStrip.innerHTML =
    `<div class="kpi-cell"><div class="kpi-label">Plan Calls</div><div class="kpi-val">${g.plan}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Visited</div><div class="kpi-val">${g.visited}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Productive</div><div class="kpi-val">${g.prod}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Prod %</div><div class="kpi-val accent">${g.prod_pct.toFixed(2)}%</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Total Stores</div><div class="kpi-val ts-accent">${g.total_stores}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Order Value (&#8377; L)</div><div class="kpi-val">${g.order_lakhs.toFixed(2)}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Compliance %</div><div class="kpi-val">${g.comp_pct.toFixed(2)}%</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Deviation</div><div class="kpi-val">${g.dev}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Not Visited</div><div class="kpi-val">${g.not_vis}</div></div>`;
  if (!rows.length) { tblBody.innerHTML = `<tr><td colspan="17" class="empty-state">No records match the selected filters for ${esc(REPORT_META.reportDate)}.</td></tr>`; return; }
  const byBr = new Map();
  for (const r of rows) { if (!byBr.has(r.branch)) byBr.set(r.branch, []); byBr.get(r.branch).push(r); }
  const branches = Array.from(byBr.keys()).sort((a, b) => a.localeCompare(b)), showBr = branches.length > 1, parts = [];
  for (const br of branches) {
    const brRows = byBr.get(br);
    if (showBr) { const ba = agg(brRows); parts.push(`<tr class="branch-banner"><td colspan="17">BRANCH: ${esc(br)} &nbsp;&bull;&nbsp; ${brRows.length} DSE(s) &nbsp;&bull;&nbsp; Total Stores: ${ba.total_stores} &nbsp;&bull;&nbsp; Order: &#8377;${ba.order_lakhs.toFixed(2)} L</td></tr>`); }
    const byStl = new Map();
    for (const r of brRows) { if (!byStl.has(r.stl)) byStl.set(r.stl, []); byStl.get(r.stl).push(r); }
    for (const stl of uniqueSorted(Array.from(byStl.keys()))) {
      const sRows = byStl.get(stl).slice().sort((a, b) => ((b.plan ? b.prod / b.plan : 0) - (a.plan ? a.prod / a.plan : 0)) || (b.order_raw - a.order_raw) || a.dse.localeCompare(b.dse));
      parts.push(`<tr class="stl-banner"><td colspan="17"><span class="sq-maroon"></span>STL: ${esc(stl)} <span class="meta-tag">(${sRows.length} DSE${sRows.length !== 1 ? "s" : ""})</span></td></tr>`);
      sRows.forEach((r, i) => {
        const pp = r.plan ? (r.prod / r.plan * 100) : 0, cp = r.plan ? ((r.plan - r.dev) / r.plan * 100) : 0;
        parts.push(`<tr class="data-row ${i % 2 ? "row-alt" : ""}"><td class="col-dse"><div class="dse-line"><span>${esc(r.dse)}</span><button type="button" class="dse-map-link" data-br="${esc(r.branch)}" data-stl="${esc(r.stl)}" data-dse="${esc(r.dse)}" title="Open route map">&#128506; Map</button></div><span class="dse-sub">${esc(r.dse_code || "")} &bull; ${r.gps_km.toFixed(1)} km</span></td><td class="num">${r.plan}</td><td class="num">${r.visited}</td><td class="num">${r.prod}</td><td class="num"><span class="pill ${pillCls(pp, 70, 45)}">${pp.toFixed(0)}%</span></td><td class="num col-ts">${r.total_stores}</td><td class="num ord">${(r.order_raw / 100000).toFixed(2)}</td><td class="tm">${esc(r.start_str)}</td><td class="tm">${esc(r.end_str)}</td><td class="tm">${esc(r.total_str)}</td><td class="num ${r.dev > 0 ? "flag-warn" : ""}">${r.dev}</td><td class="num"><span class="pill ${pillCls(cp, 95, 85)}">${cp.toFixed(0)}%</span></td><td class="num">${r.orc}</td><td class="num">${r.stk}</td><td class="num ${r.par >= 5 ? "flag-warn" : ""}">${r.par}</td><td class="num ${r.scl >= 3 ? "flag-warn" : ""}">${r.scl}</td><td class="num ${r.not_vis > 0 ? "flag-bad" : ""}">${r.not_vis}</td></tr>`);
      });
      const st = agg(sRows);
      parts.push(`<tr class="stl-subtotal"><td class="col-dse">Subtotal \u2014 ${esc(stl)}</td><td class="num">${st.plan}</td><td class="num">${st.visited}</td><td class="num">${st.prod}</td><td class="num">${st.prod_pct.toFixed(2)}%</td><td class="num col-ts-sub">${st.total_stores}</td><td class="num ord">${st.order_lakhs.toFixed(2)}</td><td class="tm">\u2014</td><td class="tm">\u2014</td><td class="tm">\u2014</td><td class="num">${st.dev}</td><td class="num">${st.comp_pct.toFixed(2)}%</td><td class="num">${st.orc}</td><td class="num">${st.stk}</td><td class="num">${st.par}</td><td class="num">${st.scl}</td><td class="num">${st.not_vis}</td></tr>`);
    }
  }
  parts.push(`<tr class="grand-total"><td class="col-dse">${esc(bSel ? bSel.toUpperCase() + " TOTAL" : "FILTERED TOTAL")}</td><td class="num">${g.plan}</td><td class="num">${g.visited}</td><td class="num">${g.prod}</td><td class="num">${g.prod_pct.toFixed(2)}%</td><td class="num ts-tot">${g.total_stores}</td><td class="num ord">${g.order_lakhs.toFixed(2)}</td><td class="tm" style="color:#CFD8C9;">\u2014</td><td class="tm" style="color:#CFD8C9;">\u2014</td><td class="tm" style="color:#CFD8C9;">\u2014</td><td class="num">${g.dev}</td><td class="num">${g.comp_pct.toFixed(2)}%</td><td class="num">${g.orc}</td><td class="num">${g.stk}</td><td class="num">${g.par}</td><td class="num">${g.scl}</td><td class="num">${g.not_vis}</td></tr>`);
  tblBody.innerHTML = parts.join("");
}

function downloadBlob(content, mime, filename) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([content], { type: mime }));
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1200);
}

function exportSummaryCSV() {
  const rows = filterSummary(""), hdr = ["branch","stl","dse_code","dse","plan","visited","prod","prod_pct","total_stores","order_lakhs","gps_km","erp_km","start_time","end_time","total_time","deviation","compliance_pct","off_route_collection","stock_available","pending_ar","store_closed","not_visited"];
  const q = v => '"' + String(v == null ? "" : v).replace(/"/g, '""') + '"';
  const lines = [hdr.join(",")];
  for (const r of rows) { lines.push([r.branch, r.stl, r.dse_code, r.dse, r.plan, r.visited, r.prod, r.plan ? (r.prod / r.plan * 100).toFixed(2) : "0.00", r.total_stores, (r.order_raw / 100000).toFixed(2), r.gps_km, r.erp_km, r.start_str, r.end_str, r.total_str, r.dev, r.plan ? ((r.plan - r.dev) / r.plan * 100).toFixed(2) : "0.00", r.orc, r.stk, r.par, r.scl, r.not_vis].map(q).join(",")); }
  downloadBlob(lines.join("\n"), "text/csv;charset=utf-8;", `sabari_ccr_${REPORT_META.reportDate}.csv`);
}

[selBranch, selSTL].forEach(el => el.addEventListener("change", () => { refreshSummaryOptions(); renderSummary(); }));
inpSearch.addEventListener("input", renderSummary);
document.getElementById("btn-reset").addEventListener("click", () => { selBranch.value = ""; selSTL.value = ""; inpSearch.value = ""; refreshSummaryOptions(); renderSummary(); });
document.getElementById("btn-csv").addEventListener("click", exportSummaryCSV);
document.getElementById("btn-print").addEventListener("click", () => window.print());
tblBody.addEventListener("click", e => { const btn = e.target.closest(".dse-map-link"); if (btn) openDseInStoreTab(btn.dataset.br, btn.dataset.stl, btn.dataset.dse, false); });

// TAB SWITCHING
const tabBtnSummary = document.getElementById("tab-btn-summary"), tabBtnStores = document.getElementById("tab-btn-stores");
const panelSummary = document.getElementById("panel-summary"), panelStores = document.getElementById("panel-stores");
let storeTabActivated = false;
function switchTab(which) {
  const isStore = which === "stores";
  tabBtnSummary.classList.toggle("active", !isStore);
  tabBtnStores.classList.toggle("active", isStore);
  tabBtnSummary.setAttribute("aria-selected", String(!isStore));
  tabBtnStores.setAttribute("aria-selected", String(isStore));
  panelSummary.classList.toggle("active", !isStore);
  panelStores.classList.toggle("active", isStore);
  if (isStore) {
    if (!storeTabActivated) { storeTabActivated = true; initMapIfNeeded(); refreshStoreOptions(); renderStoreTab(true); }
    else if (leafletMap) setTimeout(() => leafletMap.invalidateSize(), 80);
  }
}
tabBtnSummary.addEventListener("click", () => switchTab("summary"));
tabBtnStores.addEventListener("click", () => switchTab("stores"));

// TAB 2: STORE-WISE DETAILS & ROUTE MAP
const sfBranch = document.getElementById("sf-branch"), sfSTL = document.getElementById("sf-stl"), sfDSE = document.getElementById("sf-dse");
const sfRoute = document.getElementById("sf-route"), sfStatus = document.getElementById("sf-status"), sfOrder = document.getElementById("sf-order"), sfSearch = document.getElementById("sf-search");
const sWorkspace = document.getElementById("s-workspace"), storeKpiStrip = document.getElementById("store-kpi-strip"), storeThead = document.getElementById("store-thead"), storeTbody = document.getElementById("store-tbody");

const STORE_COL_DEFS = [
  { key: "seq", label: "Seq", align: "tc", presets: ["all","core","gps","comp"], def: true },
  { key: "status", label: "Status", align: "tc", presets: ["all","core","gps","comp"], def: true },
  { key: "branch", label: "Branch", align: "tl", presets: ["all"], def: true },
  { key: "stl", label: "STL", align: "tl", presets: ["all"], def: false },
  { key: "dse", label: "DSE", align: "tl", presets: ["all","core"], def: true },
  { key: "route", label: "Route", align: "tl", presets: ["all","core","gps"], def: true },
  { key: "ret_code", label: "Store Code", align: "tl", presets: ["all","core"], def: true },
  { key: "ret_name", label: "Store Name", align: "tl", presets: ["all","core","gps","comp"], def: true },
  { key: "order_val", label: "Order (\u20B9)", align: "tr", presets: ["all","core","comp"], def: true },
  { key: "prod", label: "Prod", align: "tc", presets: ["all","core","comp"], def: true },
  { key: "start_str", label: "Start Time", align: "tc", presets: ["all","core","gps"], def: true },
  { key: "end_str", label: "End Time", align: "tc", presets: ["all","gps"], def: true },
  { key: "intime_str", label: "In-Store", align: "tc", presets: ["all","core","gps"], def: true },
  { key: "gap_sec", label: "Travel Gap", align: "tc", presets: ["all","gps"], def: true },
  { key: "leg_km", label: "GPS Leg km", align: "tr", presets: ["all","gps"], def: true },
  { key: "dist_m", label: "ERP Dist (m)", align: "tr", presets: ["all","gps"], def: true },
  { key: "reason", label: "Reason", align: "tl", presets: ["all","core","comp"], def: true },
  { key: "contact1", label: "Contact 1", align: "tl", presets: ["all"], def: true },
  { key: "contact2", label: "Contact 2", align: "tl", presets: ["all"], def: false },
  { key: "channel", label: "Channel", align: "tl", presets: ["all","comp"], def: true },
  { key: "sub_channel", label: "Sub-Channel", align: "tl", presets: ["all"], def: false },
  { key: "on_route", label: "On-Route", align: "tc", presets: ["all","comp"], def: true },
  { key: "dev", label: "Deviation", align: "tc", presets: ["all","comp"], def: true },
  { key: "dev_m", label: "Dev (m)", align: "tr", presets: ["all","comp"], def: true },
  { key: "dev_reason", label: "Dev Reason", align: "tl", presets: ["all","comp"], def: true },
  { key: "gps_src", label: "GPS Src", align: "tc", presets: ["all","gps"], def: true },
  { key: "coords", label: "Lat, Lng", align: "tc", presets: ["all","gps"], def: false },
  { key: "in_mkt", label: "Market Stat", align: "tc", presets: ["all"], def: false },
  { key: "day_start", label: "Day Start", align: "tc", presets: ["all","gps"], def: false },
  { key: "p1m", label: "P1M", align: "tc", presets: ["all","comp"], def: false },
  { key: "p3m", label: "P3M", align: "tc", presets: ["all","comp"], def: false },
  { key: "ipdp", label: "IP/DP", align: "tc", presets: ["all","comp"], def: false },
  { key: "remarks", label: "Remarks", align: "tl", presets: ["all","comp"], def: true }
];

let visibleCols = new Set(STORE_COL_DEFS.filter(c => c.def).map(c => c.key));
let sortCol = "seq", sortDir = 1, currentPage = 1, pageSize = 100, selectedStoreId = null;
let currentFilteredStores = [], currentRouteStops = [], currentRoadResult = null;

function buildColPicker() {
  const pop = document.getElementById("col-picker-pop");
  pop.innerHTML = STORE_COL_DEFS.map(c => `<label><input type="checkbox" data-col="${c.key}" ${visibleCols.has(c.key) ? "checked" : ""}>${esc(c.label)}</label>`).join("");
  pop.querySelectorAll("input").forEach(inp => inp.addEventListener("change", () => { if (inp.checked) visibleCols.add(inp.dataset.col); else visibleCols.delete(inp.dataset.col); renderStoreTable(); }));
}
document.getElementById("btn-col-picker").addEventListener("click", e => { e.stopPropagation(); document.getElementById("col-picker-pop").classList.toggle("show"); });
document.addEventListener("click", e => { if (!e.target.closest("#col-picker-pop") && !e.target.closest("#btn-col-picker")) document.getElementById("col-picker-pop").classList.remove("show"); });
document.getElementById("col-preset").addEventListener("change", e => { const p = e.target.value; visibleCols = p === "all" ? new Set(STORE_COL_DEFS.map(c => c.key)) : new Set(STORE_COL_DEFS.filter(c => c.presets.includes(p)).map(c => c.key)); buildColPicker(); renderStoreTable(); });

function setViewMode(mode) {
  sWorkspace.classList.remove("mode-split", "mode-map", "mode-table");
  sWorkspace.classList.add("mode-" + mode);
  ["split", "map", "table"].forEach(m => document.getElementById("vm-" + m).classList.toggle("active", m === mode));
  if (leafletMap && mode !== "table") setTimeout(() => leafletMap.invalidateSize(), 80);
}
document.getElementById("vm-split").addEventListener("click", () => setViewMode("split"));
document.getElementById("vm-map").addEventListener("click", () => setViewMode("map"));
document.getElementById("vm-table").addEventListener("click", () => setViewMode("table"));

function filterStores(skip) {
  const b = skip === "branch" ? "" : sfBranch.value, t = skip === "stl" ? "" : sfSTL.value, d = skip === "dse" ? "" : sfDSE.value;
  const rt = skip === "route" ? "" : sfRoute.value, st = skip === "status" ? "" : sfStatus.value, ord = skip === "order" ? "" : sfOrder.value, q = sfSearch.value.trim().toLowerCase();
  return STORES.filter(r => {
    if (b && r.branch !== b) return false;
    if (t && r.stl !== t) return false;
    if (d && r.dse !== d) return false;
    if (rt && r.route !== rt) return false;
    if (st && r.status !== st) return false;
    if (ord === "ord_pos" && !(r.order_val > 0)) return false;
    if (ord === "ord_zero" && r.order_val > 0) return false;
    if (ord === "prod_yes" && r.prod !== "Yes") return false;
    if (ord === "prod_no" && r.prod === "Yes") return false;
    if (ord === "dev_yes" && r.dev !== "Yes") return false;
    if (ord === "gps_drcp" && r.gps_src !== "D") return false;
    if (ord === "gps_none" && r.gps_src !== "N") return false;
    if (q && !`${r.ret_name} ${r.ret_code} ${r.dse} ${r.dse_code} ${r.route} ${r.contact1} ${r.channel} ${r.reason} ${r.remarks} ${r.dev_reason}`.toLowerCase().includes(q)) return false;
    return true;
  });
}

function refreshStoreOptions() {
  fillSelect(sfBranch, "All Branches", uniqueSorted(STORES.map(r => r.branch)));
  fillSelect(sfSTL, "All STL", uniqueSorted(filterStores("stl").map(r => r.stl)));
  fillSelect(sfDSE, "All DSE", uniqueSorted(filterStores("dse").map(r => r.dse)));
  fillSelect(sfRoute, "All Routes", uniqueSorted(filterStores("route").map(r => r.route)));
}

function computeFilteredDistance(rows) {
  const byDse = new Map();
  for (const r of rows) {
    if (r.seq > 0 && r.lat != null && r.lng != null) {
      const k = `${r.branch}||${r.dse_code}||${r.dse}`;
      if (!byDse.has(k)) byDse.set(k, []);
      byDse.get(k).push(r);
    }
  }
  let gpsKm = 0;
  for (const grp of byDse.values()) {
    grp.sort((a, b) => a.seq - b.seq);
    for (let i = 1; i < grp.length; i++) gpsKm += haversineKm([grp[i - 1].lat, grp[i - 1].lng], [grp[i].lat, grp[i].lng]);
  }
  let erpM = 0;
  for (const r of rows) if (r.dist_m > 0) erpM += r.dist_m;
  return { gpsKm, erpKm: erpM / 1000 };
}

function getSingleSelectedDseKey(rows) {
  if (sfDSE.value) return sfDSE.value;
  const dses = new Set(rows.map(r => `${r.branch}||${r.dse_code}||${r.dse}`));
  return (dses.size === 1 && rows.length > 0) ? rows[0].dse : "";
}

function renderStoreKPIs(rows) {
  let cCnt = 0, nCnt = 0, oCnt = 0, ordSum = 0, ordStores = 0, inSec = 0, inCnt = 0, gV = 0, gD = 0, gN = 0;
  for (const r of rows) {
    if (r.status === "C") cCnt++; else if (r.status === "N") nCnt++; else oCnt++;
    ordSum += r.order_val; if (r.order_val > 0) ordStores++;
    if (r.intime_sec >= 0) { inSec += r.intime_sec; inCnt++; }
    if (r.gps_src === "V") gV++; else if (r.gps_src === "D") gD++; else gN++;
  }
  const dist = computeFilteredDistance(rows), avgSec = inCnt ? Math.round(inSec / inCnt) : -1;
  const useRoad = Boolean(currentRoadResult && getSingleSelectedDseKey(rows));
  document.getElementById("lg-c").textContent = cCnt;
  document.getElementById("lg-n").textContent = nCnt;
  document.getElementById("lg-o").textContent = oCnt;
  document.getElementById("lg-d").textContent = gD;
  document.querySelectorAll("#legend-row .leg-chip[data-st]").forEach(chip => chip.classList.toggle("active", sfStatus.value === chip.dataset.st));
  storeKpiStrip.innerHTML =
    `<div class="kpi-cell"><div class="kpi-label">Filtered Stores</div><div class="kpi-val">${rows.length}</div><div class="kpi-sub">Order &gt;0: ${ordStores}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">On-Route Covered</div><div class="kpi-val ts-accent">${cCnt}</div><div class="kpi-sub">${(cCnt+nCnt) ? ((cCnt/(cCnt+nCnt))*100).toFixed(1) : "0.0"}% of plan</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Not Covered</div><div class="kpi-val red-accent">${nCnt}</div><div class="kpi-sub">Planned, unvisited</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Off-Route</div><div class="kpi-val blue-accent">${oCnt}</div><div class="kpi-sub">Outside beat</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Total Order</div><div class="kpi-val">&#8377;${(ordSum / 100000).toFixed(2)}L</div><div class="kpi-sub">${fmtINR(ordSum)}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">Route Dist (km)</div><div class="kpi-val accent">${(useRoad ? currentRoadResult.km : dist.gpsKm).toFixed(2)}</div><div class="kpi-sub">${useRoad ? "Road (GPS " + dist.gpsKm.toFixed(1) + ")" : "ERP: " + dist.erpKm.toFixed(2) + " km"}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">In-Store Time</div><div class="kpi-val">${Math.floor(inSec / 3600)}h ${Math.floor((inSec % 3600) / 60)}m</div><div class="kpi-sub">Avg: ${fmtDurHMS(avgSec)}</div></div>` +
    `<div class="kpi-cell"><div class="kpi-label">GPS Coverage</div><div class="kpi-val">${gV + gD}/${rows.length}</div><div class="kpi-sub">Visit:${gV} DRCP:${gD} None:${gN}</div></div>`;
}

// LEAFLET MAP + SWIGGY-STYLE BIKE ANIMATION
let leafletMap = null, baseLayers = {}, activeBaseKey = "osm";
let markerLayer = null, routeAheadLayer = null, routeCoveredLayer = null, coveredLine = null, arrowLayer = null;
let markersById = new Map(), riderMarker = null;
let animState = { playing: false, rafId: null, segIdx: 0, segProg: 0, lastTs: 0, pauseUntil: 0, cumKm: [], cumOrd: [], facingLeft: false };

function makeRiderSVG() {
  return `<div class="rider-bob"><svg width="48" height="40" viewBox="0 0 64 52" fill="none" xmlns="http://www.w3.org/2000/svg"><ellipse cx="32" cy="46" rx="22" ry="4" fill="rgba(0,0,0,0.22)"/><rect x="7" y="18" width="15" height="14" rx="2.5" fill="#C97D2E" stroke="#FFFFFF" stroke-width="1.5"/><path d="M11 23h7M11 26.5h5" stroke="#FFFDF8" stroke-width="1.6" stroke-linecap="round"/><circle cx="17" cy="39" r="7.5" fill="#1F2937" stroke="#E5E7EB" stroke-width="2"/><circle cx="17" cy="39" r="2.8" fill="#9CA3AF"/><circle cx="48" cy="39" r="7.5" fill="#1F2937" stroke="#E5E7EB" stroke-width="2"/><circle cx="48" cy="39" r="2.8" fill="#9CA3AF"/><path d="M15 34h18l6-11h6l4 13H43l-4-3H22l-5 3z" fill="#22382B" stroke="#FFFFFF" stroke-width="1.3" stroke-linejoin="round"/><path d="M23 31h12l4-6" stroke="#6B9E44" stroke-width="3" stroke-linecap="round"/><path d="M51 24l10-3v8l-10-3z" fill="rgba(253,224,71,0.55)"/><circle cx="50" cy="25" r="2.5" fill="#FDE047" stroke="#854D0E" stroke-width="1"/><path d="M43 22l4-5" stroke="#374151" stroke-width="2.5" stroke-linecap="round"/><path d="M28 27l7 5-2 7" stroke="#1E293B" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/><path d="M25 27c0-7 2-11 7-11 4 0 6 4 6 9l-13 2z" fill="#16A34A" stroke="#FFFFFF" stroke-width="1.2"/><path d="M33 20l9-1" stroke="#FBBF24" stroke-width="3.2" stroke-linecap="round"/><rect x="40" y="14" width="5" height="6" rx="1" fill="#38BDF8" stroke="#FFFFFF" stroke-width="1"/><circle cx="32" cy="11" r="6.5" fill="#FFFDF8" stroke="#22382B" stroke-width="1.6"/><path d="M33 8.5h5.2a6 6 0 0 1 0 5H33z" fill="#1E293B"/><path d="M26 10c1-4 4-6 7.5-5.5" stroke="#C97D2E" stroke-width="2" stroke-linecap="round"/></svg></div>`;
}

function initMapIfNeeded() {
  const notice = document.getElementById("map-notice");
  if (typeof window.L === "undefined") {
    notice.innerHTML = "Map tiles require internet access (Leaflet CDN failed to load).<br>The Store-Wise table, filters, and CSV/KML exports below still work normally.";
    notice.classList.add("show");
    return;
  }
  if (leafletMap) return;
  leafletMap = L.map("route-map", { preferCanvas: true, zoomControl: true }).setView([8.40, 77.08], 11);
  baseLayers = {
    osm: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "&copy; OpenStreetMap" }),
    light: L.tileLayer("https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png", { maxZoom: 19, attribution: "&copy; CartoDB &copy; OSM" }),
    sat: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", { maxZoom: 19, attribution: "&copy; Esri" })
  };
  baseLayers.osm.addTo(leafletMap);
  routeAheadLayer = L.layerGroup().addTo(leafletMap);
  routeCoveredLayer = L.layerGroup().addTo(leafletMap);
  arrowLayer = L.layerGroup().addTo(leafletMap);
  markerLayer = L.layerGroup().addTo(leafletMap);

  const legCtrl = L.control({ position: "bottomleft" });
  legCtrl.onAdd = function() {
    const div = L.DomUtil.create("div", "map-inline-legend");
    div.innerHTML =
      `<div class="lg-row"><span class="leg-dot c-green"></span>On-Route Covered</div>` +
      `<div class="lg-row"><span class="leg-dot c-red"></span>Not Covered (Plan)</div>` +
      `<div class="lg-row"><span class="leg-dot c-blue"></span>Off-Route</div>` +
      `<div class="lg-row"><span class="leg-dot c-drcp"></span>Ring = DRCP GPS</div>`;
    return div;
  };
  legCtrl.addTo(leafletMap);
  setTimeout(() => leafletMap.invalidateSize(), 120);
}

document.getElementById("opt-basemap").addEventListener("change", e => {
  if (!leafletMap || !baseLayers[e.target.value]) return;
  leafletMap.removeLayer(baseLayers[activeBaseKey]);
  activeBaseKey = e.target.value;
  baseLayers[activeBaseKey].addTo(leafletMap);
});

function buildPopupHTML(r) {
  const pill = `<span class="st-pill st-${r.status}">${esc(statusLabel(r.status))}</span>`;
  const gpsB = `<span class="gps-pill gps-${r.gps_src}">${esc(gpsLabel(r.gps_src))}</span>`;
  const phoneLink = r.contact1 ? `<a href="tel:${esc(sanitizeTel(r.contact1))}" style="color:#1D4ED8;text-decoration:none;font-weight:700;">${esc(r.contact1)}</a>` : "\u2014";
  const gmaps = (r.lat != null && r.lng != null) ? `<a class="sp-link" href="https://www.google.com/maps?q=${r.lat},${r.lng}" target="_blank" rel="noopener">Google Maps</a>` : "";
  const playHere = r.seq > 0 ? `<button type="button" class="sp-link sp-play" data-play-dse="${esc(r.dse)}" data-play-br="${esc(r.branch)}" data-play-stl="${esc(r.stl)}" data-play-id="${r.id}">&#9654; Play Route</button>` : "";
  return `<div class="sp-card"><div class="sp-hdr">${pill}${gpsB}</div><div class="sp-title">${r.seq > 0 ? "#" + r.seq + " &middot; " : ""}${esc(r.ret_name)}</div><div class="sp-sub">${esc(r.ret_code)} &bull; ${esc(r.dse)} &bull; ${esc(r.route || "No Route")}</div><div class="sp-grid"><span>Order: <b>${fmtINR(r.order_val)}</b></span><span>Prod: <b>${esc(r.prod)}</b></span><span>Start: <b>${esc(r.start_str)}</b></span><span>End: <b>${esc(r.end_str)}</b></span><span>In-Store: <b>${esc(r.intime_str)}</b></span><span>Gap: <b>${fmtGap(r.gap_sec)}</b></span><span>GPS Leg: <b>${r.leg_km >= 0 ? r.leg_km.toFixed(2) + " km" : "\u2014"}</b></span><span>ERP Dist: <b>${r.dist_m >= 0 ? r.dist_m + " m" : "\u2014"}</b></span><span>Dev: <b>${esc(r.dev)}${r.dev_m >= 0 ? " (" + r.dev_m + "m)" : ""}</b></span><span>Phone: ${phoneLink}</span><span>Channel: <b>${esc(r.channel || "\u2014")}</b></span><span>Reason: <b>${esc(r.reason || "\u2014")}</b></span></div>${r.dev_reason ? `<div class="sp-rem"><b>Dev Reason:</b> ${esc(r.dev_reason)}</div>` : ""}${r.remarks ? `<div class="sp-rem"><b>Remarks:</b> ${esc(r.remarks)}</div>` : ""}<div class="sp-actions">${gmaps}${playHere}</div></div>`;
}

document.addEventListener("click", e => {
  const pb = e.target.closest("[data-play-dse]");
  if (!pb) return;
  openDseInStoreTab(pb.dataset.playBr, pb.dataset.playStl, pb.dataset.playDse, true, Number(pb.dataset.playId));
});

function renderMap(rows, fitBoundsFlag) {
  initMapIfNeeded();
  if (!leafletMap) return;
  stopPlayback();
  markerLayer.clearLayers();
  routeAheadLayer.clearLayers();
  routeCoveredLayer.clearLayers();
  coveredLine = null;
  arrowLayer.clearLayers();
  markersById.clear();
  if (riderMarker) { leafletMap.removeLayer(riderMarker); riderMarker = null; }

  const showSeq = document.getElementById("opt-seq").checked;
  const showOrd = document.getElementById("opt-ord").checked;
  const showArrows = document.getElementById("opt-arrows").checked;
  const singleDseName = getSingleSelectedDseKey(rows);
  const withGps = rows.filter(r => r.lat != null && r.lng != null);
  const noGpsCount = rows.length - withGps.length;
  const notice = document.getElementById("map-notice");

  if (!withGps.length) {
    notice.innerHTML = rows.length ? `None of the ${rows.length} filtered store(s) have GPS coordinates in either gps_productivity_report or daily_drcp_report.` : "No stores match your current filters.";
    notice.classList.add("show");
    currentRouteStops = [];
    updatePlaybackUI(0, 0);
    document.getElementById("map-route-badge").textContent = "0 plottable stores";
    return;
  }
  notice.classList.remove("show");

  currentRouteStops = [];
  let totalRouteKm = 0;
  if (singleDseName) {
    currentRouteStops = withGps.filter(r => r.seq > 0).sort((a, b) => a.seq - b.seq);
    const latlngs = (currentRoadResult && currentRoadResult.coords && currentRoadResult.coords.length > 1) ? currentRoadResult.coords : currentRouteStops.map(r => [r.lat, r.lng]);
    if (latlngs.length >= 2) L.polyline(latlngs, { color: "#475569", weight: 3.5, opacity: 0.72, dashArray: "7 6" }).addTo(routeAheadLayer);
    coveredLine = L.polyline([], { color: "#15803D", weight: 5, opacity: 0.92 }).addTo(routeCoveredLayer);

    if (showArrows && currentRouteStops.length >= 2) {
      for (let i = 0; i < currentRouteStops.length - 1; i++) {
        const p1 = [currentRouteStops[i].lat, currentRouteStops[i].lng];
        const p2 = [currentRouteStops[i + 1].lat, currentRouteStops[i + 1].lng];
        if (haversineKm(p1, p2) < 0.05) continue;
        const mid = [(p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2];
        const dy = p2[0] - p1[0], dx = (p2[1] - p1[1]) * Math.cos(((p1[0] + p2[0]) / 2) * Math.PI / 180);
        const angleDeg = (Math.atan2(dx, dy) * 180) / Math.PI;
        L.marker(mid, { interactive: false, icon: L.divIcon({ className: "route-arrow-wrap", iconSize: [12, 12], iconAnchor: [6, 6], html: `<div class="route-arrow" style="transform:rotate(${angleDeg.toFixed(1)}deg);"></div>` }) }).addTo(arrowLayer);
      }
    }

    animState.cumKm = [0];
    animState.cumOrd = [currentRouteStops[0] ? currentRouteStops[0].order_val : 0];
    for (let i = 1; i < currentRouteStops.length; i++) {
      const seg = haversineKm([currentRouteStops[i - 1].lat, currentRouteStops[i - 1].lng], [currentRouteStops[i].lat, currentRouteStops[i].lng]);
      totalRouteKm += seg;
      animState.cumKm.push(totalRouteKm);
      animState.cumOrd.push(animState.cumOrd[i - 1] + currentRouteStops[i].order_val);
    }
    const dispKm = currentRoadResult ? `${currentRoadResult.km.toFixed(2)} km (Road)` : `${totalRouteKm.toFixed(2)} km (GPS)`;
    const drcpUsed = withGps.filter(r => r.gps_src === "D").length;
    document.getElementById("map-route-badge").innerHTML = `${esc(singleDseName)} &bull; ${currentRouteStops.length} stops &bull; ${dispKm}` + (drcpUsed ? ` &bull; ${drcpUsed} DRCP` : "") + (noGpsCount ? ` &bull; ${noGpsCount} no GPS` : "");
  } else {
    const dist = computeFilteredDistance(rows);
    document.getElementById("map-route-badge").textContent = `${withGps.length} pins (${noGpsCount} no GPS) \u2022 ${dist.gpsKm.toFixed(1)} km total \u2022 Pick 1 DSE to Play`;
  }

  const useRichPins = Boolean(singleDseName) || withGps.length <= 250;
  const colorMap = { C: "#16A34A", N: "#DC2626", O: "#2563EB" };
  const boundsPts = [];

  for (const r of withGps) {
    boundsPts.push([r.lat, r.lng]);
    let marker;
    if (useRichPins) {
      const lbl = r.status === "N" ? "\u2715" : (showSeq && r.seq > 0 ? String(r.seq) : (r.status === "O" ? "O" : "\u2022"));
      const ordBadge = (showOrd && r.order_val > 0) ? `<span class="ord-tag">${esc(fmtCompactINR(r.order_val))}</span>` : "";
      const cls = `seq-pin p-${r.status}${r.order_val > 0 ? " has-order" : ""}${r.gps_src === "D" ? " is-drcp" : ""}`;
      marker = L.marker([r.lat, r.lng], {
        zIndexOffset: r.status === "N" ? 100 : (r.seq > 0 ? r.seq * 2 : 10),
        icon: L.divIcon({ className: "seq-pin-wrap", iconSize: [28, 28], iconAnchor: [14, 14], popupAnchor: [0, -14], html: `<div class="${cls}" data-mid="${r.id}">${esc(lbl)}${ordBadge}</div>` })
      });
    } else {
      marker = L.circleMarker([r.lat, r.lng], { radius: r.order_val > 0 ? 7 : 5.5, fillColor: colorMap[r.status] || "#64748B", color: r.gps_src === "D" ? "#F59E0B" : "#FFFFFF", weight: r.gps_src === "D" ? 2.2 : 1.5, fillOpacity: 0.92 });
    }
    marker.bindTooltip(`<b>${r.seq > 0 ? "#" + r.seq + " " : ""}${esc(r.ret_name)}</b><br>${esc(statusLabel(r.status))} &bull; ${fmtINR(r.order_val)}${r.start_str !== "\u2014" ? " &bull; " + esc(r.start_str) : ""}`, { direction: "top", offset: [0, -12] });
    marker.bindPopup(() => buildPopupHTML(r), { maxWidth: 300 });
    marker.on("click", () => { selectedStoreId = r.id; highlightSelectedRow(r.id); });
    marker.addTo(markerLayer);
    markersById.set(r.id, marker);
  }

  const pbSlider = document.getElementById("pb-slider");
  const playDisabled = currentRouteStops.length < 1;
  ["pb-play", "pb-restart", "pb-prev", "pb-next", "pb-slider"].forEach(id => { document.getElementById(id).disabled = playDisabled; });

  if (currentRouteStops.length >= 1) {
    animState.segIdx = 0; animState.segProg = 0;
    pbSlider.max = String(Math.max(0, currentRouteStops.length - 1)); pbSlider.value = "0";
    createOrPlaceRider(0, false); updatePlaybackUI(0, 0);
  } else {
    pbSlider.max = "0"; pbSlider.value = "0";
    document.getElementById("pb-stop-cnt").textContent = "0/0";
    document.getElementById("pb-dist-km").textContent = "0.0 / 0.0 km";
    document.getElementById("pb-order-val").textContent = "\u20B90";
    document.getElementById("pb-status-line").textContent = singleDseName ? "No sequenced GPS stops for this DSE." : "Pick a single DSE (or click Play Route inside any pin) to animate the rider";
  }

  if (fitBoundsFlag && boundsPts.length) {
    if (boundsPts.length === 1) leafletMap.setView(boundsPts[0], 16);
    else leafletMap.fitBounds(L.latLngBounds(boundsPts), { padding: [44, 44], maxZoom: 17 });
  }
}

function createOrPlaceRider(stopIdx, highlight) {
  if (!leafletMap || !currentRouteStops.length) return;
  const st = currentRouteStops[Math.min(stopIdx, currentRouteStops.length - 1)];
  const hud = `#${st.seq} &middot; ${esc(st.ret_name.slice(0, 18))} &middot; <span class="rh-ord">${esc(fmtCompactINR(st.order_val))}</span>`;
  const htmlStr = `<div class="rider-anchor${animState.playing ? " moving" : " paused"}"><div class="rider-hud">${hud}</div><div class="rider-pulse"></div><div class="rider-flip" style="transform:scaleX(${animState.facingLeft ? -1 : 1});">${makeRiderSVG()}</div></div>`;
  if (!riderMarker) {
    riderMarker = L.marker([st.lat, st.lng], { zIndexOffset: 2000, interactive: false, icon: L.divIcon({ className: "rider-marker-wrap", iconSize: [52, 52], iconAnchor: [26, 36], html: htmlStr }) }).addTo(leafletMap);
  } else {
    riderMarker.setLatLng([st.lat, st.lng]);
    const el = riderMarker.getElement();
    if (el) {
      const h = el.querySelector(".rider-hud"); if (h) h.innerHTML = hud;
      const fl = el.querySelector(".rider-flip"); if (fl) fl.style.transform = `scaleX(${animState.facingLeft ? -1 : 1})`;
      const anc = el.querySelector(".rider-anchor"); if (anc) { anc.classList.toggle("moving", animState.playing); anc.classList.toggle("paused", !animState.playing); }
    }
  }
  if (coveredLine) {
    coveredLine.setLatLngs(stopIdx > 0 ? currentRouteStops.slice(0, stopIdx + 1).map(s => [s.lat, s.lng]) : []);
  }
  if (highlight) highlightActiveMarker(st.id);
}

function highlightActiveMarker(storeId) {
  document.querySelectorAll(".seq-pin.active-stop").forEach(el => el.classList.remove("active-stop"));
  const pin = document.querySelector(`.seq-pin[data-mid="${storeId}"]`);
  if (pin) pin.classList.add("active-stop");
}

function updatePlaybackUI(stopIdx, segProg) {
  const n = currentRouteStops.length;
  if (!n) return;
  const clamped = Math.min(Math.max(0, stopIdx), n - 1), st = currentRouteStops[clamped], totKm = animState.cumKm[n - 1] || 0;
  let curKm = animState.cumKm[clamped] || 0;
  if (segProg > 0 && clamped < n - 1) curKm += (animState.cumKm[clamped + 1] - curKm) * segProg;
  document.getElementById("pb-slider").value = String(clamped);
  document.getElementById("pb-stop-cnt").textContent = `${clamped + 1}/${n}`;
  document.getElementById("pb-dist-km").textContent = `${curKm.toFixed(2)} / ${totKm.toFixed(2)} km`;
  document.getElementById("pb-order-val").textContent = fmtINR(animState.cumOrd[clamped] || 0);
  if (segProg > 0 && clamped < n - 1) {
    const nxt = currentRouteStops[clamped + 1];
    document.getElementById("pb-status-line").textContent = `Riding: #${st.seq} ${st.ret_name} \u2192 #${nxt.seq} ${nxt.ret_name}`;
  } else {
    document.getElementById("pb-status-line").textContent = `#${st.seq} ${st.ret_name} | ${st.start_str} | In-Store: ${st.intime_str} | Order: ${fmtINR(st.order_val)} (${statusLabel(st.status)})`;
  }
}

function stopPlayback() {
  animState.playing = false;
  if (animState.rafId != null) { cancelAnimationFrame(animState.rafId); animState.rafId = null; }
  const pbBtn = document.getElementById("pb-play");
  pbBtn.innerHTML = "&#9654; Play"; pbBtn.classList.remove("playing");
  if (riderMarker && riderMarker.getElement()) {
    const anc = riderMarker.getElement().querySelector(".rider-anchor");
    if (anc) { anc.classList.remove("moving"); anc.classList.add("paused"); }
  }
}

function startPlayback() {
  if (!currentRouteStops.length) return;
  if (currentRouteStops.length < 2) { createOrPlaceRider(0, true); const m = markersById.get(currentRouteStops[0].id); if (m) m.openPopup(); return; }
  if (animState.segIdx >= currentRouteStops.length - 1) { animState.segIdx = 0; animState.segProg = 0; }
  animState.playing = true; animState.lastTs = performance.now(); animState.pauseUntil = 0;
  const pbBtn = document.getElementById("pb-play");
  pbBtn.innerHTML = "&#10074;&#10074; Pause"; pbBtn.classList.add("playing");
  if (document.getElementById("pb-follow").checked) leafletMap.panTo([currentRouteStops[animState.segIdx].lat, currentRouteStops[animState.segIdx].lng], { animate: true });
  createOrPlaceRider(animState.segIdx, true);

  function step(now) {
    if (!animState.playing) return;
    const speed = parseFloat(document.getElementById("pb-speed").value) || 1;
    if (now < animState.pauseUntil) { animState.lastTs = now; animState.rafId = requestAnimationFrame(step); return; }
    const dtSec = Math.min(0.1, (now - animState.lastTs) / 1000);
    animState.lastTs = now;
    const i = animState.segIdx, a = currentRouteStops[i], b = currentRouteStops[i + 1];
    const segKm = haversineKm([a.lat, a.lng], [b.lat, b.lng]);
    const dur = Math.max(0.9, Math.min(4.0, 0.9 + segKm * 0.6)) / speed;
    animState.segProg += dtSec / dur;
    if (animState.segProg >= 1) {
      animState.segProg = 0; animState.segIdx = i + 1;
      createOrPlaceRider(animState.segIdx, true); updatePlaybackUI(animState.segIdx, 0);
      if (document.getElementById("pb-follow").checked) leafletMap.panTo([currentRouteStops[animState.segIdx].lat, currentRouteStops[animState.segIdx].lng], { animate: true, duration: 0.35 });
      if (animState.segIdx >= currentRouteStops.length - 1) {
        const endStop = currentRouteStops[animState.segIdx]; stopPlayback();
        const mk = markersById.get(endStop.id); if (mk) mk.openPopup();
        return;
      }
      animState.pauseUntil = now + Math.max(220, 900 / speed);
    } else {
      const lat = a.lat + (b.lat - a.lat) * animState.segProg, lng = a.lng + (b.lng - a.lng) * animState.segProg;
      if (Math.abs(b.lng - a.lng) > 0.00002) animState.facingLeft = b.lng < a.lng;
      if (riderMarker) {
        riderMarker.setLatLng([lat, lng]);
        const el = riderMarker.getElement();
        if (el) {
          const fl = el.querySelector(".rider-flip"); if (fl) fl.style.transform = `scaleX(${animState.facingLeft ? -1 : 1})`;
          const hd = el.querySelector(".rider-hud"); if (hd) hd.innerHTML = `Riding &rarr; #${b.seq} &middot; ${esc(b.ret_name.slice(0, 14))} &middot; <span class="rh-ord">${esc(fmtCompactINR(b.order_val))}</span>`;
          const anc = el.querySelector(".rider-anchor"); if (anc) { anc.classList.add("moving"); anc.classList.remove("paused"); }
        }
      }
      if (coveredLine) {
        const trail = currentRouteStops.slice(0, i + 1).map(s => [s.lat, s.lng]);
        trail.push([lat, lng]); coveredLine.setLatLngs(trail);
      }
      if (document.getElementById("pb-follow").checked && !leafletMap.getBounds().pad(-0.22).contains([lat, lng])) leafletMap.panTo([lat, lng], { animate: true, duration: 0.25 });
      updatePlaybackUI(i, animState.segProg);
    }
    animState.rafId = requestAnimationFrame(step);
  }
  animState.rafId = requestAnimationFrame(step);
}

document.getElementById("pb-play").addEventListener("click", () => { if (animState.playing) stopPlayback(); else startPlayback(); });
document.getElementById("pb-restart").addEventListener("click", () => { stopPlayback(); if (!currentRouteStops.length) return; animState.segIdx = 0; animState.segProg = 0; createOrPlaceRider(0, true); updatePlaybackUI(0, 0); leafletMap.panTo([currentRouteStops[0].lat, currentRouteStops[0].lng], { animate: true }); });
document.getElementById("pb-prev").addEventListener("click", () => { stopPlayback(); if (!currentRouteStops.length) return; animState.segIdx = Math.max(0, animState.segIdx - 1); animState.segProg = 0; createOrPlaceRider(animState.segIdx, true); updatePlaybackUI(animState.segIdx, 0); leafletMap.panTo([currentRouteStops[animState.segIdx].lat, currentRouteStops[animState.segIdx].lng], { animate: true }); });
document.getElementById("pb-next").addEventListener("click", () => { stopPlayback(); if (!currentRouteStops.length) return; animState.segIdx = Math.min(currentRouteStops.length - 1, animState.segIdx + 1); animState.segProg = 0; createOrPlaceRider(animState.segIdx, true); updatePlaybackUI(animState.segIdx, 0); leafletMap.panTo([currentRouteStops[animState.segIdx].lat, currentRouteStops[animState.segIdx].lng], { animate: true }); });
document.getElementById("pb-slider").addEventListener("input", e => { stopPlayback(); if (!currentRouteStops.length) return; animState.segIdx = Math.min(currentRouteStops.length - 1, Number(e.target.value) || 0); animState.segProg = 0; createOrPlaceRider(animState.segIdx, true); updatePlaybackUI(animState.segIdx, 0); if (document.getElementById("pb-follow").checked) leafletMap.panTo([currentRouteStops[animState.segIdx].lat, currentRouteStops[animState.segIdx].lng], { animate: true }); });

document.getElementById("btn-road-osrm").addEventListener("click", async () => {
  const btn = document.getElementById("btn-road-osrm");
  if (currentRoadResult) {
    currentRoadResult = null;
    btn.textContent = "\uD83D\uDEE3 Road Route";
    renderStoreKPIs(currentFilteredStores);
    renderMap(currentFilteredStores, false);
    return;
  }
  if (!currentRouteStops.length || currentRouteStops.length < 2) { alert("Select a single DSE with at least 2 GPS stops first."); return; }
  if (currentRouteStops.length > 80) { alert("Road Route snap supports up to 80 stops at once. Showing GPS straight-line distance instead."); return; }
  btn.disabled = true; btn.textContent = "Loading...";
  try {
    const coordStr = currentRouteStops.map(s => `${s.lng},${s.lat}`).join(";");
    const res = await fetch(`https://router.project-osrm.org/route/v1/driving/${coordStr}?overview=full&geometries=geojson`);
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (data.code !== "Ok" || !data.routes || !data.routes.length) throw new Error("No route");
    currentRoadResult = { km: data.routes[0].distance / 1000, coords: data.routes[0].geometry.coordinates.map(c => [c[1], c[0]]) };
    renderStoreKPIs(currentFilteredStores); renderMap(currentFilteredStores, false);
    btn.textContent = "\u2713 Road Active";
  } catch (err) {
    alert("Could not reach OSRM road routing service (" + err.message + "). Keeping GPS sequence route.");
    btn.textContent = "\uD83D\uDEE3 Road Route";
  } finally { btn.disabled = false; }
});

document.getElementById("btn-fit-map").addEventListener("click", () => { const pts = currentFilteredStores.filter(r => r.lat != null && r.lng != null).map(r => [r.lat, r.lng]); if (leafletMap && pts.length) leafletMap.fitBounds(L.latLngBounds(pts), { padding: [44, 44], maxZoom: 17 }); });
["opt-seq", "opt-ord", "opt-arrows"].forEach(id => document.getElementById(id).addEventListener("change", () => renderMap(currentFilteredStores, false)));
document.querySelectorAll("#legend-row .leg-chip[data-st]").forEach(chip => chip.addEventListener("click", () => { sfStatus.value = (sfStatus.value === chip.dataset.st) ? "" : chip.dataset.st; currentPage = 1; renderStoreTab(false); }));

// STORE-WISE TABLE
function getColValSort(r, key) {
  if (key === "seq") return r.seq > 0 ? r.seq : 999999;
  if (key === "start_str") return r.start_sec >= 0 ? r.start_sec : 999999;
  if (key === "end_str") return r.end_sec >= 0 ? r.end_sec : 999999;
  if (key === "intime_str") return r.intime_sec >= 0 ? r.intime_sec : -1;
  if (key === "gap_sec" || key === "leg_km" || key === "dist_m" || key === "dev_m") return r[key] >= 0 ? r[key] : -1;
  if (key === "order_val") return r.order_val;
  if (key === "coords") return r.lat != null ? r.lat : 999;
  return String(r[key] == null ? "" : r[key]).toLowerCase();
}
function sortStoreRows(rows) {
  return rows.slice().sort((a, b) => {
    const va = getColValSort(a, sortCol), vb = getColValSort(b, sortCol);
    if (va < vb) return -1 * sortDir;
    if (va > vb) return 1 * sortDir;
    return a.dse.localeCompare(b.dse) || ((a.seq || 999999) - (b.seq || 999999));
  });
}
function cellHTML(r, key) {
  switch (key) {
    case "seq": return r.seq > 0 ? `<span class="seq-badge b-${r.status}">${r.seq}</span>` : `<span style="color:#991B1B;font-weight:700;">\u2014</span>`;
    case "status": return `<span class="st-pill st-${r.status}">${esc(statusLabel(r.status))}</span>`;
    case "order_val": return r.order_val > 0 ? `<b>${fmtINR(r.order_val)}</b>` : `<span style="color:#9CA3AF;">\u20B90</span>`;
    case "prod": return r.prod === "Yes" ? `<span class="pill pill-good">Yes</span>` : `<span style="color:#6B7280;">No</span>`;
    case "gap_sec": return fmtGap(r.gap_sec);
    case "leg_km": return r.leg_km >= 0 ? r.leg_km.toFixed(2) : "\u2014";
    case "dist_m": return r.dist_m >= 0 ? r.dist_m.toLocaleString("en-IN") : "\u2014";
    case "dev": return r.dev === "Yes" ? `<span class="pill pill-warn">Yes</span>` : "No";
    case "dev_m": return r.dev_m >= 0 ? r.dev_m.toFixed(1) : "\u2014";
    case "gps_src": return `<span class="gps-pill gps-${r.gps_src}">${esc(gpsLabel(r.gps_src))}</span>`;
    case "coords": return (r.lat != null && r.lng != null) ? `${r.lat.toFixed(5)}, ${r.lng.toFixed(5)}` : "\u2014";
    case "contact1": return r.contact1 ? `<a href="tel:${esc(sanitizeTel(r.contact1))}" onclick="event.stopPropagation();" style="color:#1D4ED8;text-decoration:none;">${esc(r.contact1)}</a>` : "\u2014";
    case "contact2": return r.contact2 || "\u2014";
    case "ret_name": return `<b>${esc(r.ret_name)}</b>`;
    default: return esc(r[key] || "\u2014");
  }
}
function renderStoreTable() {
  const cols = STORE_COL_DEFS.filter(c => visibleCols.has(c.key));
  storeThead.innerHTML = "<tr>" + cols.map(c => `<th data-sk="${c.key}">${esc(c.label)}<span class="sa">${sortCol === c.key ? (sortDir === 1 ? "&#9650;" : "&#9660;") : "&#9650;&#9660;"}</span></th>`).join("") + "</tr>";
  storeThead.querySelectorAll("th").forEach(th => th.addEventListener("click", () => { const k = th.dataset.sk; if (sortCol === k) sortDir *= -1; else { sortCol = k; sortDir = (k === "order_val" || k === "dist_m" || k === "leg_km") ? -1 : 1; } renderStoreTable(); }));
  const sorted = sortStoreRows(currentFilteredStores), total = sorted.length, effSize = pageSize === 0 ? Math.max(1, total) : pageSize, totalPages = Math.max(1, Math.ceil(total / effSize));
  if (currentPage > totalPages) currentPage = totalPages;
  const start = (currentPage - 1) * effSize, slice = pageSize === 0 ? sorted : sorted.slice(start, start + effSize);
  document.getElementById("st-showing-info").textContent = `(${total} store rows)`;
  document.getElementById("pager-info").textContent = total ? `Showing ${start + 1}\u2013${Math.min(total, start + slice.length)} of ${total} (Page ${currentPage}/${totalPages})` : "0 rows";
  document.getElementById("pg-prev").disabled = currentPage <= 1;
  document.getElementById("pg-next").disabled = currentPage >= totalPages;
  if (!slice.length) { storeTbody.innerHTML = `<tr><td colspan="${cols.length}" class="empty-state">No store rows match the current filters.</td></tr>`; return; }
  storeTbody.innerHTML = slice.map((r, i) => `<tr class="store-row ${i % 2 ? "row-alt" : ""}${r.id === selectedStoreId ? " sel-row" : ""}" data-id="${r.id}">${cols.map(c => `<td class="${c.align}">${cellHTML(r, c.key)}</td>`).join("")}</tr>`).join("");
}
function highlightSelectedRow(id) { document.querySelectorAll("#store-tbody tr.sel-row").forEach(tr => tr.classList.remove("sel-row")); const tr = document.querySelector(`#store-tbody tr[data-id="${id}"]`); if (tr) tr.classList.add("sel-row"); }
storeTbody.addEventListener("click", e => {
  if (e.target.closest("a")) return;
  const tr = e.target.closest("tr[data-id]"); if (!tr) return;
  const id = Number(tr.dataset.id); selectedStoreId = id; highlightSelectedRow(id);
  const r = STORES[id]; if (!r || !leafletMap || r.lat == null || r.lng == null) return;
  if (sWorkspace.classList.contains("mode-table")) setViewMode("split");
  leafletMap.setView([r.lat, r.lng], Math.max(leafletMap.getZoom(), 15), { animate: true });
  const mk = markersById.get(id); if (mk) { if (mk.bringToFront) mk.bringToFront(); mk.openPopup(); }
  highlightActiveMarker(id);
});
document.getElementById("pager-size").addEventListener("change", e => { pageSize = Number(e.target.value); currentPage = 1; renderStoreTable(); });
document.getElementById("pg-prev").addEventListener("click", () => { if (currentPage > 1) { currentPage--; renderStoreTable(); } });
document.getElementById("pg-next").addEventListener("click", () => { currentPage++; renderStoreTable(); });

function renderStoreTab(fitBoundsFlag) { currentFilteredStores = filterStores(""); renderStoreKPIs(currentFilteredStores); renderMap(currentFilteredStores, fitBoundsFlag); renderStoreTable(); }
function openDseInStoreTab(br, stl, dse, autoPlay, focusStoreId) {
  currentRoadResult = null; document.getElementById("btn-road-osrm").textContent = "\uD83D\uDEE3 Road Route";
  switchTab("stores"); refreshStoreOptions();
  if (br) sfBranch.value = br; refreshStoreOptions();
  if (stl) sfSTL.value = stl; refreshStoreOptions();
  if (dse) sfDSE.value = dse;
  sfRoute.value = ""; sfStatus.value = ""; sfOrder.value = ""; sfSearch.value = "";
  refreshStoreOptions(); currentPage = 1; renderStoreTab(true);
  if (focusStoreId != null) {
    const idx = currentRouteStops.findIndex(s => s.id === focusStoreId);
    if (idx >= 0) { animState.segIdx = idx; animState.segProg = 0; createOrPlaceRider(idx, true); updatePlaybackUI(idx, 0); }
  }
  if (autoPlay) setTimeout(() => startPlayback(), 280);
}

[sfBranch, sfSTL, sfDSE, sfRoute, sfStatus, sfOrder].forEach(el => el.addEventListener("change", () => { currentRoadResult = null; document.getElementById("btn-road-osrm").textContent = "\uD83D\uDEE3 Road Route"; refreshStoreOptions(); currentPage = 1; renderStoreTab(true); }));
sfSearch.addEventListener("input", () => { currentPage = 1; renderStoreTab(false); });
document.getElementById("sf-reset").addEventListener("click", () => { currentRoadResult = null; document.getElementById("btn-road-osrm").textContent = "\uD83D\uDEE3 Road Route"; sfBranch.value = ""; sfSTL.value = ""; sfDSE.value = ""; sfRoute.value = ""; sfStatus.value = ""; sfOrder.value = ""; sfSearch.value = ""; refreshStoreOptions(); currentPage = 1; renderStoreTab(true); });

document.getElementById("sf-export-csv").addEventListener("click", () => {
  const hdr = ["branch","stl","dse_code","dse","route","seq","status","on_route","retailer_code","retailer_name","contact_1","contact_2","channel","sub_channel","start_time","end_time","in_store_time","gap_since_prev_sec","gps_leg_km","erp_dist_m","order_value","productivity","reason","deviation","dev_meter","dev_reason","latitude","longitude","gps_source","in_market_status","day_start","p1m","p3m","ip_dp","remarks"];
  const q = v => '"' + String(v == null ? "" : v).replace(/"/g, '""') + '"';
  const lines = [hdr.join(",")];
  for (const r of sortStoreRows(currentFilteredStores)) {
    lines.push([r.branch, r.stl, r.dse_code, r.dse, r.route, r.seq || "", statusLabel(r.status), r.on_route, r.ret_code, r.ret_name, r.contact1, r.contact2, r.channel, r.sub_channel, r.start_str, r.end_str, r.intime_str, r.gap_sec >= 0 ? r.gap_sec : "", r.leg_km >= 0 ? r.leg_km : "", r.dist_m >= 0 ? r.dist_m : "", r.order_val, r.prod, r.reason, r.dev, r.dev_m >= 0 ? r.dev_m : "", r.dev_reason, r.lat != null ? r.lat : "", r.lng != null ? r.lng : "", gpsLabel(r.gps_src), r.in_mkt, r.day_start, r.p1m, r.p3m, r.ipdp, r.remarks].map(q).join(","));
  }
  downloadBlob(lines.join("\n"), "text/csv;charset=utf-8;", `sabari_stores_${REPORT_META.reportDate}.csv`);
});

document.getElementById("sf-export-kml").addEventListener("click", () => {
  const xmlEsc = s => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const withGps = currentFilteredStores.filter(r => r.lat != null && r.lng != null);
  const placemarks = withGps.map(r => {
    const stStyle = r.status === "C" ? "#st-C" : (r.status === "N" ? "#st-N" : "#st-O");
    const desc = `${statusLabel(r.status)} | DSE: ${r.dse} | Order: ${fmtINR(r.order_val)} | Time: ${r.start_str}-${r.end_str} (${r.intime_str}) | GPS: ${gpsLabel(r.gps_src)}`;
    return `<Placemark><name>${xmlEsc((r.seq > 0 ? "#" + r.seq + " " : "") + r.ret_name)}</name><description>${xmlEsc(desc)}</description><styleUrl>${stStyle}</styleUrl><Point><coordinates>${r.lng},${r.lat},0</coordinates></Point></Placemark>`;
  }).join("");
  let routeLine = "";
  const singleDse = getSingleSelectedDseKey(currentFilteredStores);
  if (singleDse && currentRouteStops.length >= 2) {
    routeLine = `<Placemark><name>${xmlEsc(singleDse + " Route")}</name><Style><LineStyle><color>ff4a9e16</color><width>4</width></LineStyle></Style><LineString><tessellate>1</tessellate><coordinates>${currentRouteStops.map(r => `${r.lng},${r.lat},0`).join(" ")}</coordinates></LineString></Placemark>`;
  }
  const kml = `<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>Sabari CCR ${xmlEsc(REPORT_META.reportDate)}</name><Style id="st-C"><IconStyle><color>ff4aa316</color></IconStyle></Style><Style id="st-N"><IconStyle><color>ff2626dc</color></IconStyle></Style><Style id="st-O"><IconStyle><color>ffeb6325</color></IconStyle></Style>${routeLine}${placemarks}</Document></kml>`;
  downloadBlob(kml, "application/vnd.google-earth.kml+xml", `sabari_route_${REPORT_META.reportDate}.kml`);
});

document.getElementById("sf-print").addEventListener("click", () => window.print());

// INIT
buildColPicker();
const params = new URLSearchParams(window.location.search);
refreshSummaryOptions();
if (params.get("branch")) { const m = Array.from(selBranch.options).find(o => o.value.toLowerCase() === params.get("branch").toLowerCase()); if (m) selBranch.value = m.value; }
if (params.get("stl")) selSTL.value = params.get("stl");
refreshSummaryOptions();
renderSummary();

if (params.get("tab") === "stores" || params.get("dse")) {
  refreshStoreOptions();
  if (params.get("branch")) { const m = Array.from(sfBranch.options).find(o => o.value.toLowerCase() === params.get("branch").toLowerCase()); if (m) sfBranch.value = m.value; }
  refreshStoreOptions();
  if (params.get("stl")) sfSTL.value = params.get("stl");
  refreshStoreOptions();
  if (params.get("dse")) { const md = Array.from(sfDSE.options).find(o => o.value.toLowerCase() === params.get("dse").toLowerCase()); if (md) sfDSE.value = md.value; }
  switchTab("stores");
}
</script>
</body>
</html>"""


def build_interactive_dashboard_html(report_date_str, updated_ist_str, all_records, store_rows):
    safe_report = json.dumps(all_records, ensure_ascii=False).replace("</", "<\\/")
    safe_meta = json.dumps({"reportDate": report_date_str, "updatedIst": updated_ist_str}, ensure_ascii=False).replace("</", "<\\/")
    safe_stores = json.dumps(store_rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return (
        DASHBOARD_TEMPLATE
        .replace("__REPORT_DATE__", html.escape(report_date_str))
        .replace("__UPDATED_IST__", html.escape(updated_ist_str))
        .replace("__REPORT_DATA_JSON__", safe_report)
        .replace("__REPORT_META_JSON__", safe_meta)
        .replace("__STORE_ROWS_JSON__", safe_stores)
    )


async def render_png(html_str: str, out_path: str):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
        context = await browser.new_context(viewport={"width": 1400, "height": 960}, device_scale_factor=2)
        page = await context.new_page()
        try:
            await page.set_content(html_str, wait_until="load")
            await page.wait_for_timeout(300)
            await page.locator("#report-card").screenshot(path=out_path)
            log.info(f"Rendered graphic: {out_path}")
        finally:
            await browser.close()


def send_photo_to_telegram(photo_path: str, caption: str = ""):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    data = {"chat_id": TELEGRAM_CHAT_ID}
    if caption:
        data["caption"] = caption
    with open(photo_path, "rb") as img:
        resp = requests.post(url, data=data, files={"photo": img}, timeout=45)
    resp.raise_for_status()
    if not resp.json().get("ok"):
        raise RuntimeError(f"Telegram API error: {resp.json()}")
    log.info("Sent report graphic to Telegram successfully (image only, no caption).")


def send_html_document_to_telegram(doc_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    with open(doc_path, "rb") as f:
        data = {"chat_id": TELEGRAM_CHAT_ID}
        if caption:
            data["caption"] = caption
        resp = requests.post(url, data=data, files={"document": (os.path.basename(doc_path), f, "text/html")}, timeout=45)
    resp.raise_for_status()
    if not resp.json().get("ok"):
        raise RuntimeError(f"Telegram sendDocument error: {resp.json()}")
    log.info("Sent HTML document to Telegram successfully.")


def run_build():
    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    updated_ist_str = ist_now.strftime("%d-%m-%Y %I:%M %p")
    gps_df, drcp_df = fetch_neon_tables()
    report_date_str, all_records, store_rows = build_all_branches_summary(gps_df, drcp_df)
    if not all_records:
        log.info(f"Blank/holiday or stale report for {report_date_str} — skipping HTML and PNG generation.")
        return

    os.makedirs(os.path.dirname(OUTPUT_HTML_PATH), exist_ok=True)
    with open(OUTPUT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(build_interactive_dashboard_html(report_date_str, updated_ist_str, all_records, store_rows))
    log.info(
        f"Saved interactive dashboard: {OUTPUT_HTML_PATH} "
        f"({len(all_records)} DSE records, {len(store_rows)} store rows)"
    )

    nka_rows = [r for r in all_records if is_nka_record(r)]
    if not nka_rows:
        log.info(f"No Neyyattinkara rows for {report_date_str} — skipping NKA Telegram PNG.")
        return

    png_html = render_nka_png_html(report_date_str, group_by_stl(nka_rows), nka_rows)
    asyncio.run(render_png(png_html, OUTPUT_PNG))
    log.info(f"Built Neyyattinkara PNG ({len(nka_rows)} DSEs); caption disabled (photo-only Telegram send).")


def run_send():
    if not os.path.exists(OUTPUT_PNG):
        log.info("No Neyyattinkara PNG generated (blank/holiday or no NKA rows) — nothing sent to Telegram.")
        return
    send_photo_to_telegram(OUTPUT_PNG)
    if SEND_HTML_FILE and os.path.exists(OUTPUT_HTML_PATH):
        send_html_document_to_telegram(OUTPUT_HTML_PATH, "")


def main():
    validate_env(RUN_MODE)
    log.info(f"Starting Sabari CCR Automation Bot (mode={RUN_MODE})...")
    if RUN_MODE in ("all", "build"):
        run_build()
    if RUN_MODE in ("all", "send"):
        run_send()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log.error(f"Job failed: {exc}")
        sys.exit(1)

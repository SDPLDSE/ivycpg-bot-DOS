"""
IvyCPG Daily Automation Bot — NKA_CCR PNG + All-Branch Interactive HTML Dashboard
Source: Neon PostgreSQL (gps_productivity_report x daily_drcp_report)
Repository: SDPLDSE/ivycpg-bot-DOS
"""

import asyncio
import html
import json
import logging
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

# Live URL for the interactive HTML dashboard (GitHub Pages on main /docs)
DASHBOARD_URL      = os.environ.get(
    "DASHBOARD_URL",
    "https://sdpldse.github.io/ivycpg-bot-DOS/",
).strip()

# Execution mode: "all" (local default), "build" (PNG + HTML), "send" (Telegram)
RUN_MODE           = os.environ.get("RUN_MODE", "all").strip().lower()

# Optional: set to "1" to also attach docs/index.html directly in Telegram
SEND_HTML_FILE     = os.environ.get("SEND_HTML_FILE", "0").strip() == "1"

# Telegram PNG stays strictly filtered to Neyyattinkara
TARGET_BRANCH_CODE = "2002292082"
TARGET_BRANCH_TEXT = "neyyattinkara"

GPS_TABLE          = "gps_productivity_report"
DRCP_TABLE         = "daily_drcp_report"

OUTPUT_PNG         = "nka_ccr_report.png"
OUTPUT_CAPTION_TXT = "nka_ccr_caption.txt"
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


def clean_num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(
        series.astype(str).str.replace(r"[₹,\s]", "", regex=True),
        errors="coerce",
    ).fillna(0.0)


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

    # Drop completely empty / whitespace-only rows (e.g., blank CSV with headings)
    df = gps_df.replace(r"^\s*$", pd.NA, regex=True).dropna(how="all").copy()
    if df.empty:
        log.info(f"{GPS_TABLE} has 0 data rows (blank/headers-only).")
        return today_ist_str, []

    c_bcode   = pick_col(df, ["branch_code", "branchcode"], required=False)
    c_bname   = pick_col(df, ["branch_location", "branch_name", "branchname"], required=False)
    c_dsecode = pick_col(df, ["dse_code", "dsecode"], required=False)
    c_dsename = pick_col(df, ["dse_name", "dsename"])
    c_retcode = pick_col(df, ["retailer_code", "retailercode", "outlet_code", "store_code"], required=False)
    c_date    = pick_col(df, ["date", "visit_date", "report_date"], required=False)
    c_start   = pick_col(df, ["start_time", "starttime"], required=False)
    c_end     = pick_col(df, ["end_time", "endtime"], required=False)
    c_intime  = pick_col(df, ["intime", "in_time"], required=False)
    c_order   = pick_col(df, ["order_value", "ordervalue"])
    c_prod    = pick_col(df, ["productivity"])
    c_reason  = pick_col(df, ["reason"], required=False)
    c_dev     = pick_col(df, ["deviation"], required=False)
    c_onroute = pick_col(df, ["on_route", "onroute"])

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
                return today_ist_str, []
            df = df[df["_dt"] == pd.Timestamp(today_ist)].copy()

    df = df[df[c_dsename].notna()].copy()
    if df.empty:
        log.info(f"No valid DSE rows for {report_date_str}.")
        return report_date_str, []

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

    maps = build_stl_maps(drcp_df)
    records = []
    unmatched_stl = []

    group_keys = ["_bcode", "_bname", "_dse_code", "_dse_name"]
    for (bcode, bname, dse_code, dse_name), sub in df.groupby(group_keys, sort=False):
        stl_info = resolve_stl(bcode, dse_code, dse_name, maps)
        branch_label = bname if bname and bname != "UNKNOWN" else (stl_info["branch"] or bcode or "UNKNOWN")

        on_r = sub[sub["_on_route"] == "YES"]
        plan = len(on_r)
        visited = int(on_r["_has_intime"].sum())
        prod = int((on_r["_prod"] == "YES").sum())

        # TOTAL STORES: all rows (on-route OR off-route) with order_value > 0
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
        }
        records.append(rec)
        if stl_info["stl"] == "UNASSIGNED" and is_nka_record(rec):
            unmatched_stl.append(f"{dse_name} ({dse_code})")

    if unmatched_stl:
        log.warning(f"NKA DSEs without STL match: {unmatched_stl}")
    log.info(f"Computed {len(records)} DSE records across {len({r['branch'] for r in records})} branch(es) for {report_date_str}.")
    return report_date_str, records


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


def build_interactive_dashboard_html(report_date_str, updated_ist_str, all_records):
    safe_json = json.dumps(all_records, ensure_ascii=False).replace("</", "<\\/")
    meta_json = json.dumps({"reportDate": report_date_str, "updatedIst": updated_ist_str}, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sabari CCR — GPS &amp; Productivity Report ({html.escape(report_date_str)})</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; background: #F4F1EA; color: #1F2421; padding: 14px; line-height: 1.35; }}
  .card {{ max-width: 1480px; margin: 0 auto; background: #FFFFFF; border: 2px solid #22382B; box-shadow: 0 3px 0 #22382B; }}
  .header {{ background: #22382B; color: #F8F5EE; padding: 14px 18px; border-bottom: 3px solid #8C2D2D; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }}
  .hdr-left {{ display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .badge-branch {{ background: #8C2D2D; color: #FFFDF8; font-weight: 700; font-size: 15px; letter-spacing: 0.7px; padding: 5px 12px; border: 1px solid #C89B6E; }}
  .title-text {{ font-size: 16px; font-weight: 700; }}
  .sub-text {{ font-size: 11px; color: #D2DCCE; margin-top: 2px; }}
  .date-wrap {{ text-align: right; }}
  .date-box {{ display: inline-block; background: #C97D2E; color: #FFFFFF; font-weight: 700; font-size: 14px; padding: 5px 14px; border: 1px solid #F3D5A5; letter-spacing: 0.5px; }}
  .updated-txt {{ font-size: 10px; color: #CFD8C9; margin-top: 4px; }}
  .filters-bar {{ background: #F9F7F1; border-bottom: 1px solid #C6BEAA; padding: 10px 14px; display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; }}
  .f-group {{ display: flex; flex-direction: column; min-width: 170px; flex: 1 1 190px; }}
  .f-group label {{ font-size: 10px; font-weight: 700; color: #445047; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 3px; }}
  .f-group select, .f-group input {{ height: 34px; border: 1px solid #9FB098; border-radius: 3px; padding: 4px 8px; font-size: 12.5px; background: #FFFFFF; color: #1F2421; }}
  .f-actions {{ display: flex; gap: 6px; flex-wrap: wrap; }}
  .btn {{ height: 34px; padding: 0 12px; border: 1px solid #22382B; background: #22382B; color: #FFFDF8; font-size: 11.5px; font-weight: 700; border-radius: 3px; cursor: pointer; }}
  .btn-sec {{ background: #EAE5D8; color: #22382B; border-color: #9A927E; }}
  .kpi-strip {{ display: grid; grid-template-columns: repeat(9, minmax(85px, 1fr)); background: #EAE5D8; border-bottom: 2px solid #22382B; }}
  .kpi-cell {{ text-align: center; padding: 10px 6px; border-right: 1px solid #C6BEAA; }}
  .kpi-cell:last-child {{ border-right: none; }}
  .kpi-label {{ font-size: 9.5px; font-weight: 700; color: #4D534B; letter-spacing: 0.5px; text-transform: uppercase; }}
  .kpi-val {{ font-size: 19px; font-weight: 700; color: #1F3528; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .kpi-val.accent {{ color: #8C2D2D; }}
  .kpi-val.ts-accent {{ color: #2D5A27; }}
  .table-wrap {{ overflow-x: auto; }}
  .report-tbl {{ width: 100%; min-width: 1260px; border-collapse: collapse; font-size: 11.5px; }}
  .report-tbl th {{ background: #6B9E44; color: #FFFFFF; font-weight: 700; border: 1px solid #496F2C; padding: 8px 4px; text-align: center; font-size: 9.5px; line-height: 1.25; }}
  .report-tbl th.th-dse {{ text-align: left; padding: 8px 10px; font-size: 11px; width: 245px; background: #558234; }}
  .report-tbl th.th-ts {{ background: #4F7D30; }}
  .branch-banner td {{ background: #2C4637; color: #F7F2E7; font-weight: 700; font-size: 11.5px; padding: 6px 12px; border: 1px solid #1C2E23; }}
  .stl-banner td {{ background: #E8E1D0; color: #22382B; font-weight: 700; font-size: 11px; padding: 5px 10px; border: 1px solid #B9B09A; border-left: 4px solid #8C2D2D; }}
  .sq-maroon {{ display: inline-block; width: 7px; height: 7px; background: #8C2D2D; vertical-align: middle; margin-right: 5px; }}
  .meta-tag {{ font-weight: 400; font-size: 10px; color: #5C5546; margin-left: 6px; }}
  .data-row td {{ border: 1px solid #C8D2BC; padding: 6px 4px; white-space: nowrap; background: #FFFFFF; font-variant-numeric: tabular-nums; }}
  .data-row.row-alt td {{ background: #F6F9F2; }}
  .data-row:hover td {{ background: #EAF2DE; }}
  td.col-dse {{ text-align: left; padding-left: 10px !important; font-weight: 600; }}
  .dse-sub {{ display: block; font-weight: 400; font-size: 9.5px; color: #656E66; }}
  td.col-ts {{ background: #EFF5E8; color: #1E4620; font-weight: 700; }}
  td.col-ts-sub {{ background: #D2E3BF; color: #173311; font-weight: 700; }}
  td.num {{ text-align: center; }}
  td.ord {{ font-weight: 700; color: #1C4B33; }}
  td.tm {{ text-align: center; font-size: 10.5px; color: #363C35; }}
  .pill {{ display: inline-block; padding: 2px 6px; font-weight: 700; font-size: 10px; border-radius: 2px; min-width: 38px; text-align: center; }}
  .pill-good {{ background: #D9ECD0; color: #205218; border: 1px solid #9EC78C; }}
  .pill-warn {{ background: #FAE8C6; color: #7C4B00; border: 1px solid #E3BE78; }}
  .pill-low  {{ background: #F5D5D2; color: #8A1E1E; border: 1px solid #D99B95; }}
  .flag-warn {{ background: #FFF0D4 !important; color: #874E00; font-weight: 700; }}
  .flag-bad  {{ background: #FADAD7 !important; color: #8A1E1E; font-weight: 700; }}
  .stl-subtotal td {{ background: #DFEBD2; border: 1px solid #8FA876; padding: 5px 4px; font-weight: 700; font-size: 10.5px; color: #1C3116; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .grand-total td {{ background: #22382B; color: #FFFFFF; border: 1px solid #16241B; border-top: 3px double #C97D2E; padding: 8px 4px; font-weight: 700; font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .grand-total td.col-dse {{ color: #FFF5E1; }}
  .grand-total td.ord {{ color: #F7D488; }}
  .grand-total td.ts-tot {{ color: #C5E8A8; }}
  .empty-state {{ text-align: center; padding: 36px 16px; color: #5C5546; font-size: 13px; }}
  .footer {{ background: #ECE7DA; border-top: 1px solid #C6BEAA; padding: 7px 14px; font-size: 10px; color: #4E493E; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }}
  .sw {{ display: inline-block; width: 8px; height: 8px; vertical-align: middle; margin-right: 3px; margin-bottom: 1px; border: 1px solid rgba(0,0,0,0.25); }}
  @media (max-width: 900px) {{ .kpi-strip {{ grid-template-columns: repeat(3, 1fr); }} .kpi-cell {{ border-bottom: 1px solid #C6BEAA; }} }}
  @media print {{ @page {{ size: A4 landscape; margin: 8mm; }} body {{ background: #FFFFFF; padding: 0; }} .filters-bar, .f-actions {{ display: none !important; }} .card {{ box-shadow: none; border-width: 1px; max-width: 100%; }} .report-tbl {{ min-width: 0; font-size: 8.5px; }} }}
</style>
</head>
<body>
<div class="card">
  <div class="header">
    <div class="hdr-left">
      <span class="badge-branch" id="branch-badge">ALL_CCR</span>
      <div>
        <div class="title-text" id="report-title">GPS &amp; Productivity Daily Summary</div>
        <div class="sub-text">Sabari Distribution Pvt. Ltd. &nbsp;|&nbsp; Interactive Filter View (Branch / STL)</div>
      </div>
    </div>
    <div class="date-wrap">
      <div class="date-box">{html.escape(report_date_str)}</div>
      <div class="updated-txt">Updated: {html.escape(updated_ist_str)} IST</div>
    </div>
  </div>
  <div class="filters-bar">
    <div class="f-group"><label for="f-branch">Branch</label><select id="f-branch"></select></div>
    <div class="f-group"><label for="f-stl">STL</label><select id="f-stl"></select></div>
    <div class="f-group" style="max-width:240px;"><label for="f-search">Search DSE</label><input type="text" id="f-search" placeholder="Type DSE name or code..."></div>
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
  <div class="footer">
    <span>Source: <b>{GPS_TABLE}</b> &times; <b>{DRCP_TABLE}</b> &nbsp;|&nbsp; Total Stores: on/off-route stores with Order Value &gt; 0 &nbsp;|&nbsp; Start Time excludes deviations</span>
    <span>PROD %:&nbsp;<span class="sw" style="background:#6B9E44;"></span>&ge;70%&nbsp;&nbsp;<span class="sw" style="background:#C97D2E;"></span>45–69%&nbsp;&nbsp;<span class="sw" style="background:#B83B3B;"></span>&lt;45%</span>
  </div>
</div>
<script>
const REPORT_DATA = {safe_json};
const REPORT_META = {meta_json};
const selBranch = document.getElementById("f-branch"), selSTL = document.getElementById("f-stl"), inpSearch = document.getElementById("f-search"), kpiStrip = document.getElementById("kpi-strip"), tblBody = document.getElementById("tbl-body");
const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
const uniqueSorted = arr => Array.from(new Set(arr.filter(Boolean))).sort((a,b) => a==="UNASSIGNED"?1:b==="UNASSIGNED"?-1:a.localeCompare(b));
const fillSelect = (el, allLbl, vals) => {{ const prev = el.value; el.innerHTML = `<option value="">${{esc(allLbl)}}</option>` + vals.map(v => `<option value="${{esc(v)}}">${{esc(v)}}</option>`).join(""); el.value = (prev && vals.includes(prev)) ? prev : ""; }};
function filterSubset(skip) {{
  const b=skip==="branch"?"":selBranch.value, t=skip==="stl"?"":selSTL.value, q=inpSearch.value.trim().toLowerCase();
  return REPORT_DATA.filter(r => (!b||r.branch===b)&&(!t||r.stl===t)&&(!q||r.dse.toLowerCase().includes(q)||(r.dse_code||"").toLowerCase().includes(q)));
}}
function refreshFilterOptions() {{
  fillSelect(selBranch,"All Branches",uniqueSorted(REPORT_DATA.map(r=>r.branch)));
  fillSelect(selSTL,"All STL",uniqueSorted(filterSubset("stl").map(r=>r.stl)));
}}
function agg(rows) {{
  const o={{plan:0,visited:0,prod:0,total_stores:0,order_raw:0,dev:0,orc:0,stk:0,par:0,scl:0,not_vis:0}};
  for(const r of rows){{o.plan+=r.plan;o.visited+=r.visited;o.prod+=r.prod;o.total_stores+=r.total_stores;o.order_raw+=r.order_raw;o.dev+=r.dev;o.orc+=r.orc;o.stk+=r.stk;o.par+=r.par;o.scl+=r.scl;o.not_vis+=r.not_vis;}}
  o.prod_pct=o.plan?(o.prod/o.plan*100):0; o.comp_pct=o.plan?((o.plan-o.dev)/o.plan*100):0; o.order_lakhs=o.order_raw/100000; return o;
}}
const pillCls = (p,g,w) => p>=g?"pill-good":p>=w?"pill-warn":"pill-low";
function render() {{
  const rows=filterSubset(""), g=agg(rows), bSel=selBranch.value;
  document.getElementById("branch-badge").textContent = bSel ? bSel.toUpperCase().slice(0,6)+"_CCR" : "ALL_CCR";
  document.getElementById("report-title").textContent = "GPS & Productivity Daily Summary — " + (bSel || "All Branches");
  kpiStrip.innerHTML = `<div class="kpi-cell"><div class="kpi-label">Plan Calls</div><div class="kpi-val">${{g.plan}}</div></div><div class="kpi-cell"><div class="kpi-label">Visited</div><div class="kpi-val">${{g.visited}}</div></div><div class="kpi-cell"><div class="kpi-label">Productive</div><div class="kpi-val">${{g.prod}}</div></div><div class="kpi-cell"><div class="kpi-label">Prod %</div><div class="kpi-val accent">${{g.prod_pct.toFixed(2)}}%</div></div><div class="kpi-cell"><div class="kpi-label">Total Stores</div><div class="kpi-val ts-accent">${{g.total_stores}}</div></div><div class="kpi-cell"><div class="kpi-label">Order Value (&#8377; L)</div><div class="kpi-val">${{g.order_lakhs.toFixed(2)}}</div></div><div class="kpi-cell"><div class="kpi-label">Compliance %</div><div class="kpi-val">${{g.comp_pct.toFixed(2)}}%</div></div><div class="kpi-cell"><div class="kpi-label">Deviation</div><div class="kpi-val">${{g.dev}}</div></div><div class="kpi-cell"><div class="kpi-label">Not Visited</div><div class="kpi-val">${{g.not_vis}}</div></div>`;
  if(!rows.length){{tblBody.innerHTML=`<tr><td colspan="17" class="empty-state">No records match the selected filters for ${{esc(REPORT_META.reportDate)}}.</td></tr>`;return;}}
  const byBr=new Map(); for(const r of rows){{if(!byBr.has(r.branch))byBr.set(r.branch,[]);byBr.get(r.branch).push(r);}}
  const branches=Array.from(byBr.keys()).sort((a,b)=>a.localeCompare(b)), showBr=branches.length>1, parts=[];
  for(const br of branches){{
    const brRows=byBr.get(br);
    if(showBr){{const ba=agg(brRows); parts.push(`<tr class="branch-banner"><td colspan="17">BRANCH: ${{esc(br)}} &nbsp;&bull;&nbsp; ${{brRows.length}} DSE(s) &nbsp;&bull;&nbsp; Total Stores: ${{ba.total_stores}} &nbsp;&bull;&nbsp; Order: &#8377;${{ba.order_lakhs.toFixed(2)}} L</td></tr>`);}}
    const byStl=new Map(); for(const r of brRows){{if(!byStl.has(r.stl))byStl.set(r.stl,[]);byStl.get(r.stl).push(r);}}
    for(const stl of uniqueSorted(Array.from(byStl.keys()))){{
      const sRows=byStl.get(stl).slice().sort((a,b)=>((b.plan?b.prod/b.plan:0)-(a.plan?a.prod/a.plan:0))||(b.order_raw-a.order_raw)||a.dse.localeCompare(b.dse));
      parts.push(`<tr class="stl-banner"><td colspan="17"><span class="sq-maroon"></span>STL: ${{esc(stl)}} <span class="meta-tag">(${{sRows.length}} DSE${{sRows.length!==1?"s":""}})</span></td></tr>`);
      sRows.forEach((r,i)=>{{
        const pp=r.plan?(r.prod/r.plan*100):0, cp=r.plan?((r.plan-r.dev)/r.plan*100):0;
        parts.push(`<tr class="data-row ${{i%2?"row-alt":""}}"><td class="col-dse">${{esc(r.dse)}}<span class="dse-sub">${{esc(r.dse_code||"")}}</span></td><td class="num">${{r.plan}}</td><td class="num">${{r.visited}}</td><td class="num">${{r.prod}}</td><td class="num"><span class="pill ${{pillCls(pp,70,45)}}">${{pp.toFixed(0)}}%</span></td><td class="num col-ts">${{r.total_stores}}</td><td class="num ord">${{(r.order_raw/100000).toFixed(2)}}</td><td class="tm">${{esc(r.start_str)}}</td><td class="tm">${{esc(r.end_str)}}</td><td class="tm">${{esc(r.total_str)}}</td><td class="num ${{r.dev>0?"flag-warn":""}}">${{r.dev}}</td><td class="num"><span class="pill ${{pillCls(cp,95,85)}}">${{cp.toFixed(0)}}%</span></td><td class="num">${{r.orc}}</td><td class="num">${{r.stk}}</td><td class="num ${{r.par>=5?"flag-warn":""}}">${{r.par}}</td><td class="num ${{r.scl>=3?"flag-warn":""}}">${{r.scl}}</td><td class="num ${{r.not_vis>0?"flag-bad":""}}">${{r.not_vis}}</td></tr>`);
      }});
      const st=agg(sRows);
      parts.push(`<tr class="stl-subtotal"><td class="col-dse">Subtotal — ${{esc(stl)}}</td><td class="num">${{st.plan}}</td><td class="num">${{st.visited}}</td><td class="num">${{st.prod}}</td><td class="num">${{st.prod_pct.toFixed(2)}}%</td><td class="num col-ts-sub">${{st.total_stores}}</td><td class="num ord">${{st.order_lakhs.toFixed(2)}}</td><td class="tm">—</td><td class="tm">—</td><td class="tm">—</td><td class="num">${{st.dev}}</td><td class="num">${{st.comp_pct.toFixed(2)}}%</td><td class="num">${{st.orc}}</td><td class="num">${{st.stk}}</td><td class="num">${{st.par}}</td><td class="num">${{st.scl}}</td><td class="num">${{st.not_vis}}</td></tr>`);
    }}
  }}
  parts.push(`<tr class="grand-total"><td class="col-dse">${{esc(bSel?bSel.toUpperCase()+" TOTAL":"FILTERED TOTAL")}}</td><td class="num">${{g.plan}}</td><td class="num">${{g.visited}}</td><td class="num">${{g.prod}}</td><td class="num">${{g.prod_pct.toFixed(2)}}%</td><td class="num ts-tot">${{g.total_stores}}</td><td class="num ord">${{g.order_lakhs.toFixed(2)}}</td><td class="tm" style="color:#CFD8C9;">—</td><td class="tm" style="color:#CFD8C9;">—</td><td class="tm" style="color:#CFD8C9;">—</td><td class="num">${{g.dev}}</td><td class="num">${{g.comp_pct.toFixed(2)}}%</td><td class="num">${{g.orc}}</td><td class="num">${{g.stk}}</td><td class="num">${{g.par}}</td><td class="num">${{g.scl}}</td><td class="num">${{g.not_vis}}</td></tr>`);
  tblBody.innerHTML = parts.join("");
}}
function exportCSV() {{
  const rows=filterSubset(""), hdr=["branch","stl","dse_code","dse","plan","visited","prod","prod_pct","total_stores","order_lakhs","start_time","end_time","total_time","deviation","compliance_pct","off_route_collection","stock_available","pending_ar","store_closed","not_visited"];
  const q=v=>'"'+String(v==null?"":v).replace(/"/g,'""')+'"';
  const lines=[hdr.join(",")];
  for(const r of rows){{lines.push([r.branch,r.stl,r.dse_code,r.dse,r.plan,r.visited,r.prod,r.plan?(r.prod/r.plan*100).toFixed(2):"0.00",r.total_stores,(r.order_raw/100000).toFixed(2),r.start_str,r.end_str,r.total_str,r.dev,r.plan?((r.plan-r.dev)/r.plan*100).toFixed(2):"0.00",r.orc,r.stk,r.par,r.scl,r.not_vis].map(q).join(","));}}
  const a=document.createElement("a"); a.href=URL.createObjectURL(new Blob([lines.join("\\n")],{{type:"text/csv;charset=utf-8;"}})); a.download=`sabari_ccr_${{REPORT_META.reportDate}}.csv`; document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}}
[selBranch,selSTL].forEach(el=>el.addEventListener("change",()=>{{refreshFilterOptions();render();}}));
inpSearch.addEventListener("input",render);
document.getElementById("btn-reset").addEventListener("click",()=>{{selBranch.value="";selSTL.value="";inpSearch.value="";refreshFilterOptions();render();}});
document.getElementById("btn-csv").addEventListener("click",exportCSV);
document.getElementById("btn-print").addEventListener("click",()=>window.print());
const params=new URLSearchParams(window.location.search); refreshFilterOptions();
if(params.get("branch")){{const m=Array.from(selBranch.options).find(o=>o.value.toLowerCase()===params.get("branch").toLowerCase());if(m)selBranch.value=m.value;}}
if(params.get("stl"))selSTL.value=params.get("stl");
refreshFilterOptions(); render();
</script>
</body>
</html>"""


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


def send_photo_to_telegram(photo_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    with open(photo_path, "rb") as img:
        resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption}, files={"photo": img}, timeout=45)
    resp.raise_for_status()
    if not resp.json().get("ok"):
        raise RuntimeError(f"Telegram API error: {resp.json()}")
    log.info("Sent report graphic to Telegram successfully.")


def send_html_document_to_telegram(doc_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    with open(doc_path, "rb") as f:
        resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption}, files={"document": (os.path.basename(doc_path), f, "text/html")}, timeout=45)
    resp.raise_for_status()
    if not resp.json().get("ok"):
        raise RuntimeError(f"Telegram sendDocument error: {resp.json()}")
    log.info("Sent HTML document to Telegram successfully.")


def run_build():
    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    updated_ist_str = ist_now.strftime("%d-%m-%Y %I:%M %p")
    gps_df, drcp_df = fetch_neon_tables()
    report_date_str, all_records = build_all_branches_summary(gps_df, drcp_df)
    if not all_records:
        log.info(f"Blank/holiday or stale report for {report_date_str} — skipping HTML and PNG generation.")
        return

    os.makedirs(os.path.dirname(OUTPUT_HTML_PATH), exist_ok=True)
    with open(OUTPUT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(build_interactive_dashboard_html(report_date_str, updated_ist_str, all_records))
    log.info(f"Saved interactive dashboard: {OUTPUT_HTML_PATH} ({len(all_records)} DSE records)")

    nka_rows = [r for r in all_records if is_nka_record(r)]
    if not nka_rows:
        log.info(f"No Neyyattinkara rows for {report_date_str} — skipping NKA Telegram PNG.")
        return

    grand = agg_metrics(nka_rows)
    png_html = render_nka_png_html(report_date_str, group_by_stl(nka_rows), nka_rows)
    asyncio.run(render_png(png_html, OUTPUT_PNG))

    caption = (
        f"NKA_CCR Daily Summary ({report_date_str})\n"
        f"Plan: {grand['plan']} | Visited: {grand['visited']} | "
        f"Prod: {grand['prod']} ({grand['prod_pct']:.2f}%) | Total Stores: {grand['total_stores']}\n"
        f"Order: ₹{grand['order_lakhs']:.2f} L | Compliance: {grand['comp_pct']:.2f}%"
    )
    if DASHBOARD_URL:
        caption += f"\nInteractive Report (Filter Branch / STL):\n{DASHBOARD_URL}"
    with open(OUTPUT_CAPTION_TXT, "w", encoding="utf-8") as f:
        f.write(caption)


def run_send():
    if not os.path.exists(OUTPUT_PNG) or not os.path.exists(OUTPUT_CAPTION_TXT):
        log.info("No Neyyattinkara PNG generated (blank/holiday or no NKA rows) — nothing sent to Telegram.")
        return
    with open(OUTPUT_CAPTION_TXT, "r", encoding="utf-8") as f:
        caption = f.read().strip()
    send_photo_to_telegram(OUTPUT_PNG, caption)
    if SEND_HTML_FILE and os.path.exists(OUTPUT_HTML_PATH):
        send_html_document_to_telegram(OUTPUT_HTML_PATH, "Interactive CCR Dashboard (open in browser)")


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

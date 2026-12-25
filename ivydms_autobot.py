"""
IvyCPG Daily Automation Bot — NKA_CCR (Neon PostgreSQL -> Telegram Graphic)
Repository: ivycpg-bot-DOS
"""

import asyncio
import html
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

TARGET_BRANCH_CODE = "2002292082"
TARGET_BRANCH_TEXT = "neyyattinkara"

GPS_TABLE          = "gps_productivity_report"
DRCP_TABLE         = "daily_drcp_report"
OUTPUT_PNG         = "nka_ccr_report.png"

# Optional manual override: {"SDNKA_MS102": "RAJESH R"}
MANUAL_STL_FALLBACK = {}

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
log.addHandler(_handler)


def validate_env():
    missing = [
        name for name, val in (
            ("DATABASE_URL", DATABASE_URL),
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
    """Returns seconds since midnight (0..86399) for min/max comparison."""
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
    period = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12:02d}:{m:02d}:{s:02d} {period}"


def fmt_duration_hm(total_sec: int) -> str:
    if total_sec is None or total_sec < 0:
        return "0 hr 0 min"
    hrs = int(total_sec) // 3600
    mins = (int(total_sec) % 3600) // 60
    return f"{hrs} hr {mins} min"


def clean_num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(
        series.astype(str).str.replace(r"[₹,\s]", "", regex=True),
        errors="coerce",
    ).fillna(0.0)


def extract_numeric_id(text_val: str):
    if not text_val:
        return None
    m = re.search(r"(\d{3,})\s*$", str(text_val).strip())
    return m.group(1) if m else None


def norm_key(val) -> str:
    if pd.isna(val):
        return ""
    return re.sub(r"\s+", " ", str(val).strip().upper())


def fetch_neon_tables():
    engine = create_engine(normalize_db_url(DATABASE_URL), pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            gps_df = pd.read_sql(text(f'SELECT * FROM public."{GPS_TABLE}"'), conn)
            drcp_df = pd.read_sql(
                text(
                    f'SELECT * FROM public."{DRCP_TABLE}" '
                    f"WHERE CAST(branchcode AS TEXT) = :bcode "
                    f"OR LOWER(COALESCE(branchname, '')) LIKE :bname"
                ),
                conn,
                params={"bcode": TARGET_BRANCH_CODE, "bname": f"%{TARGET_BRANCH_TEXT}%"},
            )
    finally:
        engine.dispose()

    log.info(f"Loaded {GPS_TABLE}: {len(gps_df)} rows | cols={list(gps_df.columns)}")
    log.info(f"Loaded {DRCP_TABLE} (NKA): {len(drcp_df)} rows | cols={list(drcp_df.columns)}")
    return gps_df, drcp_df


def build_stl_maps(drcp_df: pd.DataFrame):
    if drcp_df.empty:
        log.warning("No Neyyattinkara rows found in daily_drcp_report!")
        return {}, {}, {}

    code_col = pick_col(drcp_df, ["dsecode", "dse_code"])
    name_col = pick_col(drcp_df, ["dsename", "dse_name"], required=False)
    stl_col = pick_col(drcp_df, ["stlname", "stl_name"])
    date_col = pick_col(drcp_df, ["date", "visitdate", "report_date", "drcpdate"], required=False)

    work = drcp_df.copy()
    work["_stl"] = work[stl_col].fillna("").astype(str).str.strip().str.upper()
    work = work[(work["_stl"] != "") & (~work["_stl"].str.contains("VACANT"))]

    if date_col:
        work["_dt"] = parse_smart_date(work[date_col])
        work = work.sort_values("_dt", ascending=False, na_position="last")

    by_code, by_name, by_numid = {}, {}, {}

    for code_val, grp in work.groupby(work[code_col].apply(norm_key)):
        if not code_val:
            continue
        stl_val = grp["_stl"].iloc[0] if date_col else grp["_stl"].mode().iloc[0]
        by_code[code_val] = stl_val
        num_id = extract_numeric_id(code_val)
        if num_id:
            by_numid[num_id] = stl_val

    if name_col:
        for name_val, grp in work.groupby(work[name_col].apply(norm_key)):
            if not name_val or "VACANT" in name_val:
                continue
            stl_val = grp["_stl"].iloc[0] if date_col else grp["_stl"].mode().iloc[0]
            by_name[name_val] = stl_val
            num_id = extract_numeric_id(name_val)
            if num_id and num_id not in by_numid:
                by_numid[num_id] = stl_val

    log.info(
        f"STL map built: {len(by_code)} DSE codes across "
        f"{sorted(set(by_code.values()))}"
    )
    return by_code, by_name, by_numid


def resolve_stl(dse_code, dse_name, by_code, by_name, by_numid):
    ck = norm_key(dse_code)
    nk = norm_key(dse_name)
    if ck in MANUAL_STL_FALLBACK:
        return MANUAL_STL_FALLBACK[ck]
    if ck in by_code:
        return by_code[ck]
    if nk in by_name:
        return by_name[nk]
    nk_base = re.sub(r"(\s*_\s*\d+|\s*\([^)]*\))\s*$", "", nk).strip()
    if nk_base in by_name:
        return by_name[nk_base]
    for candidate in (nk, ck):
        num_id = extract_numeric_id(candidate)
        if num_id and num_id in by_numid:
            return by_numid[num_id]
    return "UNASSIGNED"


def build_ccr_summary(gps_df: pd.DataFrame, drcp_df: pd.DataFrame):
    today_ist = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
    today_ist_str = today_ist.strftime("%d-%m-%Y")

    # Drop completely empty / whitespace-only rows (e.g., blank CSV with headings)
    df = gps_df.replace(r"^\s*$", pd.NA, regex=True).dropna(how="all").copy()
    if df.empty:
        log.info(f"{GPS_TABLE} has 0 data rows (blank/headers-only) — skipping Telegram send.")
        return today_ist_str, [], []

    c_bcode   = pick_col(df, ["branch_code", "branchcode"], required=False)
    c_bname   = pick_col(df, ["branch_location", "branch_name", "branchname"], required=False)
    c_dsecode = pick_col(df, ["dse_code", "dsecode"], required=False)
    c_dsename = pick_col(df, ["dse_name", "dsename"])
    c_date    = pick_col(df, ["date", "visit_date", "report_date"], required=False)
    c_start   = pick_col(df, ["start_time", "starttime"], required=False)
    c_end     = pick_col(df, ["end_time", "endtime"], required=False)
    c_intime  = pick_col(df, ["intime", "in_time"], required=False)
    c_order   = pick_col(df, ["order_value", "ordervalue"])
    c_prod    = pick_col(df, ["productivity"])
    c_reason  = pick_col(df, ["reason"], required=False)
    c_dev     = pick_col(df, ["deviation"], required=False)
    c_onroute = pick_col(df, ["on_route", "onroute"])

    # Filter strictly to Neyyattinkara
    mask = pd.Series(False, index=df.index)
    if c_bcode:
        bcode_clean = df[c_bcode].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
        mask = mask | (bcode_clean == TARGET_BRANCH_CODE)
    if c_bname:
        mask = mask | df[c_bname].fillna("").astype(str).str.lower().str.contains(TARGET_BRANCH_TEXT)
    if not c_bcode and not c_bname:
        raise KeyError("gps_productivity_report has neither branch_code nor branch_location/branch_name.")

    df = df[mask].copy()
    if df.empty:
        log.info(f"No Neyyattinkara rows found in {GPS_TABLE} — skipping Telegram send.")
        return today_ist_str, [], []

    # Select target report date (REPORT_DATE env var, else strictly today IST)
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
                latest_label = (
                    valid_dates.max().strftime("%d-%m-%Y")
                    if not valid_dates.empty
                    else "none"
                )
                log.info(
                    f"No Neyyattinkara data for today ({today_ist_str}); "
                    f"latest valid date in DB is {latest_label}. Skipping Telegram send."
                )
                return today_ist_str, [], []
            df = df[df["_dt"] == pd.Timestamp(today_ist)].copy()

    # Guard against placeholder rows with missing DSE name
    df = df[df[c_dsename].notna()].copy()
    if df.empty:
        log.info(f"No valid Neyyattinkara rows for {report_date_str} — skipping Telegram send.")
        return report_date_str, [], []

    log.info(f"Processing {len(df)} Neyyattinkara rows for date {report_date_str}")

    # Normalize columns matching CCR_TEMPLETE_VER0.3.xlsx formulas
    df["_dse_name"]   = df[c_dsename].astype(str).str.strip()
    df["_dse_code"]   = df[c_dsecode].fillna("").astype(str).str.strip() if c_dsecode else ""
    df["_on_route"]   = df[c_onroute].fillna("").astype(str).str.strip().str.upper()
    df["_prod"]       = df[c_prod].fillna("").astype(str).str.strip().str.upper()
    df["_reason"]     = df[c_reason].fillna("").astype(str).str.strip().str.lower() if c_reason else ""
    if c_dev:
        df["_dev_eff"] = df[c_dev].apply(
            lambda x: "YES" if pd.isna(x) or str(x).strip() == "" else str(x).strip().upper()
        )
    else:
        df["_dev_eff"] = "NO"
    df["_order_raw"]  = clean_num(df[c_order])
    df["_intime_sec"] = df[c_intime].apply(parse_duration_seconds) if c_intime else None
    df["_has_intime"] = df["_intime_sec"].notna()
    df["_start_sec"]  = df[c_start].apply(parse_clock_seconds) if c_start else None
    df["_end_sec"]    = df[c_end].apply(parse_clock_seconds) if c_end else None

    by_code, by_name, by_numid = build_stl_maps(drcp_df)
    unassigned = []
    dse_records = []

    group_keys = ["_dse_code", "_dse_name"] if c_dsecode else ["_dse_name"]
    for keys, sub in df.groupby(group_keys, sort=False):
        if c_dsecode:
            dse_code, dse_name = keys
        else:
            dse_code, dse_name = "", keys

        stl_name = resolve_stl(dse_code, dse_name, by_code, by_name, by_numid)
        if stl_name == "UNASSIGNED":
            unassigned.append(f"{dse_name} ({dse_code})")

        on_r = sub[sub["_on_route"] == "YES"]
        plan = len(on_r)
        visited = int(on_r["_has_intime"].sum())
        prod = int((on_r["_prod"] == "YES").sum())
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

        dse_records.append({
            "stl": stl_name,
            "dse": dse_name,
            "dse_code": dse_code,
            "plan": plan,
            "visited": visited,
            "prod": prod,
            "order_raw": order_raw,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "total_sec": total_sec,
            "dev": dev,
            "orc": orc,
            "stk": stk,
            "par": par,
            "scl": scl,
            "not_vis": plan - visited,
        })

    if unassigned:
        log.warning(f"Unmatched DSEs placed under UNASSIGNED: {unassigned}")

    grouped = {}
    for rec in dse_records:
        grouped.setdefault(rec["stl"], []).append(rec)

    ordered_groups = []
    stl_order = sorted(k for k in grouped.keys() if k != "UNASSIGNED")
    if "UNASSIGNED" in grouped:
        stl_order.append("UNASSIGNED")

    for stl in stl_order:
        rows = sorted(
            grouped[stl],
            key=lambda r: (
                -(r["prod"] / r["plan"] if r["plan"] else 0),
                -r["order_raw"],
                r["dse"],
            ),
        )
        ordered_groups.append((stl, rows))

    return report_date_str, ordered_groups, dse_records


def agg_metrics(rows):
    plan = sum(r["plan"] for r in rows)
    visited = sum(r["visited"] for r in rows)
    prod = sum(r["prod"] for r in rows)
    order_raw = sum(r["order_raw"] for r in rows)
    dev = sum(r["dev"] for r in rows)
    orc = sum(r["orc"] for r in rows)
    stk = sum(r["stk"] for r in rows)
    par = sum(r["par"] for r in rows)
    scl = sum(r["scl"] for r in rows)
    return {
        "plan": plan,
        "visited": visited,
        "prod": prod,
        "prod_pct": (prod / plan * 100.0) if plan else 0.0,
        "order_lakhs": order_raw / 100000.0,
        "dev": dev,
        "comp_pct": ((plan - dev) / plan * 100.0) if plan else 0.0,
        "orc": orc,
        "stk": stk,
        "par": par,
        "scl": scl,
        "not_vis": plan - visited,
    }


def pill_class(pct, good_thr, warn_thr):
    if pct >= good_thr:
        return "pill-good"
    if pct >= warn_thr:
        return "pill-warn"
    return "pill-low"


def render_html(report_date_str, ordered_groups, all_rows):
    grand = agg_metrics(all_rows)
    body_html = []

    for stl, rows in ordered_groups:
        stl_esc = html.escape(stl)
        n_dse = len(rows)
        body_html.append(f"""
          <tr class="stl-banner">
            <td colspan="16"><span class="sq-maroon"></span> STL: {stl_esc}
              <span class="stl-count">({n_dse} DSE{"s" if n_dse != 1 else ""})</span>
            </td>
          </tr>
        """)
        for i, r in enumerate(rows):
            prod_pct = (r["prod"] / r["plan"] * 100.0) if r["plan"] else 0.0
            comp_pct = ((r["plan"] - r["dev"]) / r["plan"] * 100.0) if r["plan"] else 0.0
            order_l = r["order_raw"] / 100000.0
            stripe = "row-alt" if i % 2 == 1 else ""
            dse_label = html.escape(r["dse"])
            body_html.append(f"""
              <tr class="data-row {stripe}">
                <td class="col-dse" title="{dse_label}">{dse_label}</td>
                <td class="num">{r["plan"]}</td>
                <td class="num">{r["visited"]}</td>
                <td class="num">{r["prod"]}</td>
                <td class="num"><span class="pill {pill_class(prod_pct, 70, 45)}">{prod_pct:.0f}%</span></td>
                <td class="num ord">{order_l:.2f}</td>
                <td class="tm">{fmt_clock_ampm(r["start_sec"])}</td>
                <td class="tm">{fmt_clock_ampm(r["end_sec"])}</td>
                <td class="tm">{fmt_duration_hm(r["total_sec"])}</td>
                <td class="num {'flag-warn' if r['dev'] > 0 else ''}">{r["dev"]}</td>
                <td class="num"><span class="pill {pill_class(comp_pct, 95, 85)}">{comp_pct:.0f}%</span></td>
                <td class="num">{r["orc"]}</td>
                <td class="num">{r["stk"]}</td>
                <td class="num {'flag-warn' if r['par'] >= 5 else ''}">{r["par"]}</td>
                <td class="num {'flag-warn' if r['scl'] >= 3 else ''}">{r["scl"]}</td>
                <td class="num {'flag-bad' if r['not_vis'] > 0 else ''}">{r["not_vis"]}</td>
              </tr>
            """)
        st = agg_metrics(rows)
        body_html.append(f"""
          <tr class="stl-subtotal">
            <td class="col-dse">Subtotal — {stl_esc}</td>
            <td class="num">{st["plan"]}</td>
            <td class="num">{st["visited"]}</td>
            <td class="num">{st["prod"]}</td>
            <td class="num">{st["prod_pct"]:.2f}%</td>
            <td class="num ord">{st["order_lakhs"]:.2f}</td>
            <td class="tm">—</td>
            <td class="tm">—</td>
            <td class="tm">—</td>
            <td class="num">{st["dev"]}</td>
            <td class="num">{st["comp_pct"]:.2f}%</td>
            <td class="num">{st["orc"]}</td>
            <td class="num">{st["stk"]}</td>
            <td class="num">{st["par"]}</td>
            <td class="num">{st["scl"]}</td>
            <td class="num">{st["not_vis"]}</td>
          </tr>
        """)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: "Liberation Sans", "DejaVu Sans", Arial, sans-serif;
    background: #F4F1EA;
    padding: 16px;
    color: #1F2421;
  }}
  #report-card {{
    width: 1260px;
    background: #FFFFFF;
    border: 2px solid #22382B;
    box-shadow: 0 3px 0 #22382B;
  }}
  .header {{
    background: #22382B;
    color: #F8F5EE;
    padding: 12px 16px;
    border-bottom: 3px solid #8C2D2D;
    width: 100%;
    border-collapse: collapse;
  }}
  .header td {{ vertical-align: middle; }}
  .badge-branch {{
    display: inline-block;
    background: #8C2D2D;
    color: #FFFDF8;
    font-weight: 700;
    font-size: 16px;
    letter-spacing: 0.8px;
    padding: 4px 12px;
    border: 1px solid #C89B6E;
    margin-right: 10px;
  }}
  .title-text {{
    display: inline-block;
    font-size: 15.5px;
    font-weight: 700;
    letter-spacing: 0.4px;
    vertical-align: middle;
  }}
  .sub-text {{
    display: block;
    font-size: 11px;
    color: #D2DCCE;
    margin-top: 3px;
    letter-spacing: 0.25px;
  }}
  .date-box {{
    display: inline-block;
    background: #C97D2E;
    color: #FFFFFF;
    font-weight: 700;
    font-size: 14.5px;
    padding: 5px 14px;
    border: 1px solid #F3D5A5;
    letter-spacing: 0.6px;
  }}
  .kpi-strip {{
    width: 100%;
    border-collapse: collapse;
    background: #EAE5D8;
    border-bottom: 2px solid #22382B;
  }}
  .kpi-cell {{
    text-align: center;
    padding: 9px 6px;
    border-right: 1px solid #C6BEAA;
  }}
  .kpi-cell:last-child {{ border-right: none; }}
  .kpi-label {{
    font-size: 9.5px;
    font-weight: 700;
    color: #4D534B;
    letter-spacing: 0.7px;
    text-transform: uppercase;
  }}
  .kpi-val {{
    font-size: 19px;
    font-weight: 700;
    color: #1F3528;
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
  }}
  .kpi-val.accent {{ color: #8C2D2D; }}
  .report-tbl {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 11px;
  }}
  .report-tbl th {{
    background: #6B9E44;
    color: #FFFFFF;
    font-weight: 700;
    border: 1px solid #496F2C;
    padding: 6px 2px;
    text-align: center;
    font-size: 9.5px;
    letter-spacing: 0.2px;
    line-height: 1.25;
  }}
  .report-tbl th.th-dse {{
    text-align: left;
    padding: 8px 10px;
    vertical-align: bottom;
    font-size: 11.5px;
    width: 260px;
    background: #558234;
  }}
  .report-tbl th.th-vert {{ height: 74px; vertical-align: middle; }}
  .stl-banner td {{
    background: #E8E1D0;
    color: #22382B;
    font-weight: 700;
    font-size: 11px;
    padding: 6px 10px;
    border: 1px solid #B9B09A;
    border-left: 4px solid #8C2D2D;
    letter-spacing: 0.4px;
  }}
  .sq-maroon {{
    display: inline-block;
    width: 7px;
    height: 7px;
    background: #8C2D2D;
    vertical-align: middle;
    margin-bottom: 1px;
  }}
  .stl-count {{
    font-weight: 400;
    color: #5C5546;
    font-size: 10px;
  }}
  .data-row td {{
    border: 1px solid #C8D2BC;
    padding: 6px 4px;
    white-space: nowrap;
    background: #FFFFFF;
    font-variant-numeric: tabular-nums;
  }}
  .data-row.row-alt td {{ background: #F6F9F2; }}
  td.col-dse {{
    text-align: left;
    padding-left: 10px !important;
    padding-right: 6px !important;
    font-weight: 600;
    color: #1F2421;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  td.num {{ text-align: center; }}
  td.ord {{ font-weight: 700; color: #1C4B33; }}
  td.tm {{ text-align: center; font-size: 10px; color: #363C35; }}
  .pill {{
    display: inline-block;
    padding: 2px 6px;
    font-weight: 700;
    font-size: 10px;
    border-radius: 2px;
    min-width: 38px;
    text-align: center;
  }}
  .pill-good {{ background: #D9ECD0; color: #205218; border: 1px solid #9EC78C; }}
  .pill-warn {{ background: #FAE8C6; color: #7C4B00; border: 1px solid #E3BE78; }}
  .pill-low  {{ background: #F5D5D2; color: #8A1E1E; border: 1px solid #D99B95; }}
  .flag-warn {{ background: #FFF0D4 !important; color: #874E00; font-weight: 700; }}
  .flag-bad  {{ background: #FADAD7 !important; color: #8A1E1E; font-weight: 700; }}
  .stl-subtotal td {{
    background: #DFEBD2;
    border: 1px solid #8FA876;
    padding: 6px 4px;
    font-weight: 700;
    font-size: 10.5px;
    color: #1C3116;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  .grand-total td {{
    background: #22382B;
    color: #FFFFFF;
    border: 1px solid #16241B;
    border-top: 3px double #C97D2E;
    padding: 8px 4px;
    font-weight: 700;
    font-size: 11px;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  .grand-total td.col-dse {{ color: #FFF5E1; letter-spacing: 0.4px; }}
  .grand-total td.ord {{ color: #F7D488; }}
  .footer {{
    background: #ECE7DA;
    border-top: 1px solid #C6BEAA;
    padding: 6px 12px;
    font-size: 9.5px;
    color: #4E493E;
    width: 100%;
    border-collapse: collapse;
  }}
  .sw {{
    display: inline-block;
    width: 8px;
    height: 8px;
    vertical-align: middle;
    margin-right: 3px;
    margin-bottom: 1px;
    border: 1px solid rgba(0, 0, 0, 0.25);
  }}
</style>
</head>
<body>
<div id="report-card">
  <table class="header">
    <tr>
      <td>
        <span class="badge-branch">NKA_CCR</span>
        <span class="title-text">GPS & Productivity Daily Summary — Neyyattinkara</span>
        <span class="sub-text">Sabari Distribution Pvt. Ltd.  |  Branch Code: {TARGET_BRANCH_CODE}  |  Split by STL</span>
      </td>
      <td style="text-align:right; width:170px;">
        <span class="date-box">{html.escape(report_date_str)}</span>
      </td>
    </tr>
  </table>

  <table class="kpi-strip">
    <tr>
      <td class="kpi-cell"><div class="kpi-label">Plan Calls</div><div class="kpi-val">{grand["plan"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Visited</div><div class="kpi-val">{grand["visited"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Productive</div><div class="kpi-val">{grand["prod"]}</div></td>
      <td class="kpi-cell"><div class="kpi-label">Prod %</div><div class="kpi-val accent">{grand["prod_pct"]:.2f}%</div></td>
      <td class="kpi-cell"><div class="kpi-label">Order Value (₹ L)</div><div class="kpi-val">{grand["order_lakhs"]:.2f}</div></td>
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
        <th class="th-vert" style="width:58px;">PROD %</th>
        <th class="th-vert" style="width:56px;">ORDER<br>(₹ L)</th>
        <th class="th-vert" style="width:78px;">START<br>TIME</th>
        <th class="th-vert" style="width:78px;">END<br>TIME</th>
        <th class="th-vert" style="width:76px;">TOTAL<br>TIME</th>
        <th class="th-vert" style="width:48px;">DEV.</th>
        <th class="th-vert" style="width:62px;">COMP.<br>%</th>
        <th class="th-vert" style="width:54px;">OFF-<br>ROUTE<br>COLL.</th>
        <th class="th-vert" style="width:54px;">STOCK<br>AVAIL.</th>
        <th class="th-vert" style="width:52px;">PEND.<br>AR</th>
        <th class="th-vert" style="width:54px;">STORE<br>CLOSED</th>
        <th class="th-vert" style="width:54px;">NOT<br>VISITED</th>
      </tr>
    </thead>
    <tbody>
      {"".join(body_html)}
      <tr class="grand-total">
        <td class="col-dse">NEYYATTINKARA TOTAL</td>
        <td class="num">{grand["plan"]}</td>
        <td class="num">{grand["visited"]}</td>
        <td class="num">{grand["prod"]}</td>
        <td class="num">{grand["prod_pct"]:.2f}%</td>
        <td class="num ord">{grand["order_lakhs"]:.2f}</td>
        <td class="tm" style="color:#CFD8C9;">—</td>
        <td class="tm" style="color:#CFD8C9;">—</td>
        <td class="tm" style="color:#CFD8C9;">—</td>
        <td class="num">{grand["dev"]}</td>
        <td class="num">{grand["comp_pct"]:.2f}%</td>
        <td class="num">{grand["orc"]}</td>
        <td class="num">{grand["stk"]}</td>
        <td class="num">{grand["par"]}</td>
        <td class="num">{grand["scl"]}</td>
        <td class="num">{grand["not_vis"]}</td>
      </tr>
    </tbody>
  </table>

  <table class="footer">
    <tr>
      <td>Source: <b>{GPS_TABLE}</b> × <b>{DRCP_TABLE}</b>  |  Order values in ₹ Lakhs  |  Start Time excludes deviations</td>
      <td style="text-align:right;">
        PROD %: 
        <span class="sw" style="background:#6B9E44;"></span>≥70%  
        <span class="sw" style="background:#C97D2E;"></span>45–69%  
        <span class="sw" style="background:#B83B3B;"></span><45%
      </td>
    </tr>
  </table>
</div>
</body>
</html>
"""


async def render_png(html_str: str, out_path: str):
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = await browser.new_context(
            viewport={"width": 1340, "height": 900},
            device_scale_factor=2,
        )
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
        resp = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"photo": img},
            timeout=45,
        )
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API returned error: {payload}")
    log.info("Sent report graphic to Telegram successfully.")


async def main():
    validate_env()
    log.info("Starting Neyyattinkara CCR Telegram Bot (Neon PostgreSQL)...")

    gps_df, drcp_df = fetch_neon_tables()
    report_date_str, ordered_groups, all_rows = build_ccr_summary(gps_df, drcp_df)
    if not all_rows:
        log.info(f"Blank/holiday or stale report for {report_date_str} — nothing sent to Telegram.")
        return
    grand = agg_metrics(all_rows)

    html_str = render_html(report_date_str, ordered_groups, all_rows)
    await render_png(html_str, OUTPUT_PNG)

    caption = (
        f"NKA_CCR Daily Summary ({report_date_str})\n"
        f"Plan: {grand['plan']} | Visited: {grand['visited']} | "
        f"Prod: {grand['prod']} ({grand['prod_pct']:.2f}%)\n"
        f"Order: ₹{grand['order_lakhs']:.2f} L | Compliance: {grand['comp_pct']:.2f}%"
    )
    send_photo_to_telegram(OUTPUT_PNG, caption)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        log.error(f"Job failed: {exc}")
        sys.exit(1)

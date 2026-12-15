import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

import pandas as pd
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

HOME_URL = "https://market.sec.or.th/public/idisc/th/r246"
BASE_URL = "https://market.sec.or.th/public/idisc/th/Viewmore/r246-2"
OUTPUT_FILE = "data/sec_r246_2.csv"

TEXT_COLS = [
    "company",
    "symbol",
    "reporter",
    "method",
    "security_type",
    "transaction_date",
    "remark",
    "pdf_url",
    "doc_no",
]
NUM_COLS = [
    "pct_before",
    "pct_transacted",
    "pct_after",
    "group_pct_before",
    "group_pct_transacted",
    "group_pct_after",
]
OUTPUT_COLS = [
    "company",
    "symbol",
    "reporter",
    "method",
    "security_type",
    "pct_before",
    "pct_transacted",
    "pct_after",
    "transaction_date",
    "group_pct_before",
    "group_pct_transacted",
    "group_pct_after",
    "remark",
    "pdf_url",
    "doc_no",
]


def get_session() -> cffi_requests.Session:
    session = cffi_requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": HOME_URL,
        "Upgrade-Insecure-Requests": "1",
    })
    # แวะหน้าหลักเพื่อรับ Cookie ก่อน
    try:
        warm = session.get(HOME_URL, timeout=30)
        print(f"Warm-up {HOME_URL} -> HTTP {warm.status_code}")
    except Exception as e:
        print(f"Warm-up warning: {e}")
    return session


def extract_symbol(company_name: str) -> str:
    match = re.search(r"\(([^()]+)\)\s*$", company_name)
    return match.group(1).strip() if match else ""


def parse_number(value: str):
    cleaned = value.replace(",", "").replace("%", "").strip()
    if not cleaned or cleaned == "-":
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_thai_date(date_str: str) -> str:
    try:
        d, m, y = date_str.strip().split("/")
        year_ce = int(y) - 543 if int(y) > 2400 else int(y)
        return f"{year_ce:04d}-{int(m):02d}-{int(d):02d}"
    except Exception:
        return date_str.strip()


def generate_date_chunks(start_date: date, end_date: date, chunk_days: int = 60):
    curr = start_date
    while curr <= end_date:
        chunk_end = min(curr + timedelta(days=chunk_days - 1), end_date)
        yield curr.strftime("%Y%m%d"), chunk_end.strftime("%Y%m%d")
        curr = chunk_end + timedelta(days=1)


def map_header_to_field(header_text: str) -> str | None:
    h_no_space = re.sub(r"\s+", "", header_text)

    if "ชื่อกิจการ" in h_no_space or "ชื่อหลักทรัพย์" in h_no_space or h_no_space in ("หลักทรัพย์", "กิจการ"):
        return "company"
    if "ชื่อผู้ได้มา" in h_no_space or "ผู้ได้มา" in h_no_space:
        return "reporter"
    if "วิธีการ" in h_no_space:
        return "method"
    if "ประเภทหลักทรัพย์" in h_no_space:
        return "security_type"
    if "วันที่ได้มา" in h_no_space or "วันที่" in h_no_space:
        return "transaction_date"
    if "กลุ่ม" in h_no_space:
        if "ก่อน" in h_no_space:
            return "group_pct_before"
        if "หลัง" in h_no_space:
            return "group_pct_after"
        return "group_pct_transacted"
    if "%" in h_no_space:
        if "ก่อน" in h_no_space:
            return "pct_before"
        if "หลัง" in h_no_space:
            return "pct_after"
        return "pct_transacted"
    if "หมายเหตุ" in h_no_space:
        return "remark"
    if "PDF" in h_no_space.upper():
        return "pdf_url"
    if "หมายเลข" in h_no_space:
        return "doc_no"
    return None


def fetch_chunk(session: cffi_requests.Session, date_from: str, date_to: str, date_type: str = "1") -> list[dict]:
    params = {
        "DateType": date_type,
        "DateFrom": date_from,
        "DateTo": date_to,
    }
    resp = session.get(BASE_URL, params=params, timeout=45)

    if resp.status_code != 200:
        server_hdr = resp.headers.get("server", "unknown")
        snippet = " ".join(resp.text[:300].split())
        raise RuntimeError(
            f"HTTP {resp.status_code} (server={server_hdr}) | body={snippet}"
        )

    soup = BeautifulSoup(resp.text, "lxml")
    records = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        header_idx = None
        col_map = []
        for i, tr in enumerate(rows):
            cells = tr.find_all(["th", "td"])
            mapped = [map_header_to_field(c.get_text(" ", strip=True)) for c in cells]
            if "reporter" in mapped and "transaction_date" in mapped:
                header_idx = i
                col_map = mapped
                break

        if header_idx is None:
            continue

        for tr in rows[header_idx + 1:]:
            tds = tr.find_all("td")
            if len(tds) != len(col_map):
                continue

            row_data = {col: "" for col in TEXT_COLS}
            for col in NUM_COLS:
                row_data[col] = None

            for field, td in zip(col_map, tds):
                if not field:
                    continue

                if field == "pdf_url":
                    link_tag = td.find("a", href=True)
                    row_data[field] = urljoin(BASE_URL, link_tag["href"]) if link_tag else ""
                elif field == "doc_no":
                    row_data[field] = re.sub(r"\s+", "", td.get_text())
                elif field == "transaction_date":
                    row_data[field] = parse_thai_date(" ".join(td.get_text().split()))
                elif field in NUM_COLS:
                    row_data[field] = parse_number(td.get_text())
                else:
                    row_data[field] = " ".join(td.get_text().split())

            row_data["symbol"] = extract_symbol(row_data["company"])
            records.append(row_data)

    return records


def normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    for col in TEXT_COLS:
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str).str.strip()

    for col in NUM_COLS:
        if col not in df.columns:
            df[col] = None
        df[col] = pd.to_numeric(df[col], errors="coerce")

    return df[OUTPUT_COLS]


def main():
    bkk_tz = timezone(timedelta(hours=7))
    today = datetime.now(bkk_tz).date()

    lookback_days = int(os.getenv("LOOKBACK_DAYS", "1000"))
    incremental_days = int(os.getenv("INCREMENTAL_DAYS", "14"))
    chunk_days = int(os.getenv("CHUNK_DAYS", "60"))
    date_type = os.getenv("DATE_TYPE", "1")
    force_full = os.getenv("FORCE_FULL_REFRESH", "false").lower() == "true"
    keep_rolling_window = os.getenv("KEEP_ROLLING_WINDOW", "false").lower() == "true"

    file_exists = os.path.exists(OUTPUT_FILE)

    if not file_exists or force_full:
        start_date = today - timedelta(days=lookback_days)
        mode = f"FULL BACKFILL ({lookback_days} days)"
    else:
        start_date = today - timedelta(days=incremental_days)
        mode = f"INCREMENTAL ({incremental_days} days)"

    chunks = list(generate_date_chunks(start_date, today, chunk_days))
    print(f"Mode: {mode} | DateType={date_type} | {start_date} -> {today} ({len(chunks)} chunks)")

    session = get_session()
    all_records = []
    consecutive_errors = 0

    for idx, (c_from, c_to) in enumerate(chunks, start=1):
        try:
            rows = fetch_chunk(session, c_from, c_to, date_type)
            all_records.extend(rows)
            consecutive_errors = 0
            print(f"[{idx}/{len(chunks)}] {c_from} -> {c_to}: {len(rows)} rows")
        except Exception as e:
            consecutive_errors += 1
            print(f"[{idx}/{len(chunks)}] ERROR {c_from} -> {c_to}: {e}")
            if consecutive_errors >= 2:
                print("Aborting early due to repeated HTTP errors.")
                sys.exit(1)

        if idx < len(chunks):
            time.sleep(1.5)

    df_new = normalize_df(pd.DataFrame(all_records)) if all_records else pd.DataFrame(columns=OUTPUT_COLS)
    print(f"Total newly fetched rows: {len(df_new)}")

    if df_new.empty and not file_exists:
        print("No data fetched on initial run. Failing job.")
        sys.exit(1)

    if file_exists and not force_full:
        df_old = normalize_df(pd.read_csv(OUTPUT_FILE, encoding="utf-8-sig", dtype=str))
        df_all = pd.concat([df_old, df_new], ignore_index=True)
    else:
        df_all = df_new

    df_all = df_all.drop_duplicates(
        subset=[
            "doc_no",
            "company",
            "reporter",
            "method",
            "security_type",
            "transaction_date",
            "pct_transacted",
            "pdf_url",
        ],
        keep="last",
    )

    if keep_rolling_window:
        cutoff_date = (today - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        df_all = df_all[df_all["transaction_date"] >= cutoff_date]

    df_all = df_all.sort_values(
        by=["transaction_date", "doc_no", "reporter"],
        ascending=[False, False, True],
    ).reset_index(drop=True)

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    df_all.to_csv(OUTPUT_FILE, index=False, encoding="utf-8-sig")
    print(f"Saved {len(df_all)} total rows to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()

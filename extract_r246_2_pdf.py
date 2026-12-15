import base64
import io
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unicodedata

import pandas as pd
import pdfplumber
from curl_cffi import requests as cffi_requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options

HOME_URL = "https://market.sec.or.th/public/idisc/th/r246"
VIEWMORE_URL = "https://market.sec.or.th/public/idisc/th/Viewmore/r246-2"
INPUT_CSV = "data/sec_r246_2.csv"
OUTPUT_CSV = "data/sec_r246_2_pdf_extracted.csv"
ERROR_CSV = "data/sec_r246_2_pdf_errors.csv"

SAVE_EVERY = 20
REQUEST_DELAY = (0.30, 0.70)
SELENIUM_DOWNLOAD_TIMEOUT = 20

OUTPUT_COLUMNS = [
    "source_row", "source_pdf_url", "source_reference_no",
    "reference_no", "form_type", "company_name", "security_symbol",
    "transaction_date", "transaction_type", "transaction_channel",
    "broker_name", "biglot", "section_2_2", "section_2_3", "submission_date",
    "highest_price_90_days", "highest_price_date",
    "reporter_name", "contact_person", "report_purpose",
    "section_8_1_stock_type", "section_8_2_convertible_type",
    "section_8_3_other_type",
    "common_before_units", "common_before_voting_rights", "common_before_percent",
    "common_transaction_units", "common_transaction_voting_rights", "common_transaction_percent",
    "common_after_units", "common_after_voting_rights", "common_after_percent",
    "preferred_before_units", "preferred_before_voting_rights", "preferred_before_percent",
    "preferred_transaction_units", "preferred_transaction_voting_rights", "preferred_transaction_percent",
    "preferred_after_units", "preferred_after_voting_rights", "preferred_after_percent",
    "section_10", "section_11", "section_12",
    "reference_match", "extraction_status", "error_message",
]


def clean_text(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    value = unicodedata.normalize("NFKC", str(value))
    value = re.sub(r"\(cid:\d+\)", "", value)
    value = value.replace("\u200b", "").replace("\xa0", " ")
    # แก้ลำดับสระ/วรรณยุกต์ที่มักผิดจาก wkhtmltopdf
    value = value.replace("ํา", "ำ").replace("า่", "่า").replace("า้", "้า")
    value = value.replace("หน่า ย", "หน่าย").replace("ผ่า น", "ผ่าน").replace("หน่ว ย", "หน่วย")
    return re.sub(r"\s+", " ", value).strip()


def compact_text(value):
    return re.sub(r"\s+", "", clean_text(value))


def first_match(pattern, text, flags=re.S):
    match = re.search(pattern, text, flags)
    return clean_text(match.group(1)) if match else ""


def selected(label, section):
    pattern = rf"\(\s*[✓✔√]\s*\)\s*{label}"
    return bool(re.search(pattern, section, re.I))


def section_between(text, start_no, end_no=None):
    if end_no is None:
        pattern = rf"(?ms)^\s*{start_no}\.\s*(.*)$"
    else:
        pattern = rf"(?ms)^\s*{start_no}\.\s*(.*?)(?=^\s*{end_no}\.\s*)"
    match = re.search(pattern, text)
    return match.group(1) if match else ""


def numeric(value, percent=False):
    value = clean_text(value).replace(",", "")
    if not value:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", value)
    if not match:
        return None
    number = float(match.group())
    return number if percent else int(number)


def find_holding_rows(pdf):
    """รวมรายการในข้อ 9 แยกหุ้นสามัญ/หุ้นบุริมสิทธิ โดยไม่ใช้แถวรวมซ้ำ"""
    buckets = {
        "common": [0, 0, 0.0, 0, 0, 0.0, 0, 0, 0.0],
        "preferred": [0, 0, 0.0, 0, 0, 0.0, 0, 0, 0.0],
    }
    found = {"common": False, "preferred": False}

    for page in pdf.pages:
        for table in page.extract_tables() or []:
            for row in table or []:
                if not row or len(row) < 11:
                    continue
                security_type = compact_text(row[1])
                security_type_lower = security_type.lower()
                if "หุ้นสามัญ" in security_type or "commonshares" in security_type_lower:
                    key = "common"
                elif "หุ้นบุริมสิทธิ" in security_type or "preferredshares" in security_type_lower:
                    key = "preferred"
                else:
                    continue

                values = []
                for index, cell in enumerate(row[2:11]):
                    values.append(numeric(cell, percent=index in (2, 5, 8)))
                if any(value is None for value in values):
                    continue

                found[key] = True
                buckets[key] = [a + b for a, b in zip(buckets[key], values)]

    return {
        key: (buckets[key] if found[key] else [None] * 9)
        for key in buckets
    }


def extract_checked_labels(section, labels):
    section = clean_text(section)
    return ", ".join(label for label in labels if selected(re.escape(label), section))


def extract_selected_detail(section, label_pattern):
    """อ่านข้อความที่กรอกต่อท้ายตัวเลือกซึ่งถูกติ๊ก จนถึง checkbox/ข้อถัดไป"""
    section = clean_text(section)
    pattern = (
        rf"\(\s*[✓✔√]\s*\)\s*{label_pattern}\s*(.*?)"
        rf"(?=\(\s*(?:[✓✔√])?\s*\)|\b2\.[23]\b|$)"
    )
    match = re.search(pattern, section, re.I)
    return clean_text(match.group(1)) if match else ""


def parse_pdf(pdf_bytes, source_row, source_url, source_reference):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages_text = [page.extract_text(x_tolerance=2, y_tolerance=3) or "" for page in pdf.pages]
        text = "\n".join(pages_text)
        flat = clean_text(text)

        sec2 = section_between(text, 2, 3)
        sec7 = section_between(text, 7, 8)
        sec8 = section_between(text, 8, 9)
        sec10 = section_between(text, 10, 11)
        sec12 = section_between(text, 12, None)

        holdings = find_holding_rows(pdf)
        common = holdings["common"]
        preferred = holdings["preferred"]

        reference_no = first_match(r"เลขอ้างอิง\s*([0-9-]+)", flat)
        company_name = first_match(
            r"1\.\s*ช[^\s]*อกิจการ\s*บมจ\.\s*(.*?)\s*ช[^\s]*อย[^\s]*\s*หลักทรัพย์", flat
        )
        security_symbol = first_match(
            r"ช[^\s]*อย[^\s]*\s*หลักทรัพย์\s*([^\s]+).*?2\.\s*วัน", flat
        )

        transaction_type = extract_checked_labels(sec2, ["การได้มา", "การจำหน่าย"])
        channel_options = [
            ("ผ่าน ต.ล.ท. โดยผ่านบริษัทหลักทรัพย์", r"ผ่าน\s*ต\.ล\.ท\.\s*โดยผ่านบริษัทหลักทรัพย์"),
            ("ซื้อขายกันโดยตรง", r"ซื?้?อขายกันโดยตรง"),
            ("ซื้อหุ้นเพิ่มทุนเกินสิทธิ", r"ซื?้?อหุ้นเพิ?่?มทุนเกินสิทธิ"),
            ("ใช้สิทธิแปลงสภาพ", r"ใช้สิทธิแปลงสภาพ"),
            ("ทางมรดก", r"ทางมรดก"),
            ("อื่นๆ", r"อื?่?น\s*ๆ"),
        ]
        sec2_clean = clean_text(sec2)
        transaction_channel = ", ".join(
            name for name, pattern in channel_options if selected(pattern, sec2_clean)
        )

        broker_name = ""
        biglot = ""
        broker_match = re.search(
            r"บริษัทหลักทรัพย์(ไทย|ต่างประเทศ)\s+(.+?)(?=\n\s*\(\s*\)|\n\s*ซื้อขายกันโดยตรง)",
            sec2, re.S
        )
        if broker_match:
            broker_name = clean_text(broker_match.group(2))

        direct_detail = extract_selected_detail(sec2, r"ซื?้?อขายกันโดยตรง")
        other_detail = extract_selected_detail(sec2, r"อื?่?น\s*ๆ\s*\(โปรดระบุ\)")
        option_detail = direct_detail or other_detail
        if option_detail:
            broker_name = option_detail

        biglot_match = re.search(r"\bBiglot\b\s*(.*)$", broker_name, re.I)
        if biglot_match:
            biglot = clean_text(biglot_match.group(1))
            broker_name = clean_text(broker_name[:biglot_match.start()])

        section_2_2_options = [
            ("การเริ่มต้นความเป็นบุคคลที่กระทำการร่วมกัน (concert party)",
             r"การเริ?มต้นความเป.?นบุคคลที?กระทำการร.?วมกัน\s*\(concert party\)"),
            ("การสิ้นสุดความเป็น concert party",
             r"การสิ?นสุดความเป.?น\s*concert party"),
        ]
        section_2_3_options = [
            ("การได้มาซึ่งนิติบุคคลตามมาตรา 258",
             r"การได้มาซึ?งนิติบุคคลตามมาตรา\s*258"),
            ("การสิ้นสุดความเป็นนิติบุคคลตามมาตรา 258",
             r"การสิ?นสุดความเป.?นนิติบุคคลตามมาตรา\s*258"),
        ]
        section_2_2 = ", ".join(
            name for name, pattern in section_2_2_options if selected(pattern, sec2_clean)
        )
        section_2_3 = ", ".join(
            name for name, pattern in section_2_3_options if selected(pattern, sec2_clean)
        )

        report_purpose = extract_checked_labels(
            sec7,
            ["รายงานตามมาตรา 246", "แก้ไขหรือเพิ่มเติมแบบ 246-2", "รายงานตามมาตรา 247"]
        )

        stock_types = extract_checked_labels(sec8, ["หุ้นสามัญ", "หุ้นบุริมสิทธิ"])
        convertible_types = extract_checked_labels(
            sec8,
            ["ใบสำคัญแสดงสิทธิที่จะซื้อหุ้น (warrant)", "หุ้นกู้แปลงสภาพ (CD)",
             "ใบแสดงสิทธิในการซื้อหุ้นเพิ่มทุนที่โอนสิทธิได้ (TSR)",
             "ใบสำคัญแสดงสิทธิอนุพันธ์ (DW)"]
        )
        other_type = first_match(r"8\.3\s*อื่นๆ\s*(?:\(ระบุ\))?\s*([^\n]*)", text)

        section_10 = extract_checked_labels(
            sec10,
            ["ความเป็นบุคคลที่กระทำการร่วมกัน (concert party)",
             "ความเป็นนิติบุคคลตามมาตรา 258",
             "การเริ่มต้นความเป็นบุคคลที่กระทำการร่วมกัน (concert party)",
             "การได้มาซึ่งนิติบุคคลตามมาตรา 258",
             "การสิ้นสุดความเป็นบุคคลที่กระทำการร่วมกัน (concert party)",
             "การสิ้นสุดความเป็นนิติบุคคลตามมาตรา 258"]
        )
        section_11 = "chain principle" if "มาตรา 247" in report_purpose else ""
        section_12 = extract_checked_labels(
            sec12,
            ["จะทำคำเสนอซื้อหลักทรัพย์ทั้งหมดของกิจการ",
             "จะลดสัดส่วนการถือหุ้นของกิจการลงให้ต่ำกว่าจุดที่ต้องทำคำเสนอซื้อ",
             "ได้รับผ่อนผันการทำคำเสนอซื้อจากสำนักงาน หรือจากคณะอนุกรรมการวินิจฉัยการเข้าถือหลักทรัพย์เพื่อครอบงำกิจการ",
             "ได้รับยกเว้นการทำคำเสนอซื้อหลักทรัพย์", "อื่นๆ"]
        )

        transaction_date = first_match(r"2\.\s*วัน.*?รายงาน\s*(\d{2}/\d{2}/\d{4})", flat)
        submission_date = first_match(r"3\.\s*วัน.*?ก\.ล\.ต\.\s*(\d{2}/\d{2}/\d{4})", flat)
        highest_price = first_match(r"เป.?นวันแรก\)\s*([0-9,.]+)\s*บาท", flat)
        highest_price_date = first_match(r"เป.?นวันแรก\).*?บาท.*?(\d{2}/\d{2}/\d{4})", flat)
        reporter_name = first_match(r"5\.\s*ข้อมูล.*?รายงาน\s*ช[^\s]*อ\s*(.*?)\s*6\.", flat)
        contact_person = first_match(r"6\.\s*บุคคล.*?ก\.ล\.ต\.\(ถ้ามี\)\s*(.*?)\s*7\.", flat)

        # แบบภาษาอังกฤษ
        is_english = bool(re.search(r"Report of the Acquisition|The business", flat, re.I))
        if is_english:
            reference_no = first_match(r"Reference\s*([0-9-]+)", flat)
            company_name = first_match(
                r"1\.\s*The business[’']?\s*(.*?)\s*Securities Code\s*:", flat, re.I
            )
            security_symbol = first_match(
                r"Securities Code\s*:\s*([^\s]+)", flat, re.I
            )
            transaction_date = first_match(
                r"2\.\s*Date of action resulting in reporting\s*(\d{2}/\d{2}/\d{4})", flat, re.I
            )
            submission_date = first_match(
                r"3\.\s*Date of filing this report to the SEC\s*(\d{2}/\d{2}/\d{4})", flat, re.I
            )

            transaction_type = extract_checked_labels(sec2, ["Acquisition", "Disposition"])
            english_channels = [
                ("Through the Stock Exchange of Thailand via a securities company",
                 r"Through the Stock Exchange of Thailand via a securities company"),
                ("Direct sale/purchase", r"Direct sale/purchase"),
                ("Subscription in excess of rights offering", r"Subscription in excess of rights offering"),
                ("Exercise of conversion rights", r"Exercise of conversion rights"),
                ("By way of inheritance", r"By way of inheritance"),
                ("Other", r"Other\s*\(please\s*specify\)"),
            ]
            transaction_channel = ", ".join(
                name for name, pattern in english_channels if selected(pattern, sec2_clean)
            )

            broker_name = ""
            biglot = ""
            english_broker = re.search(
                r"(?:Thai|Foreign)\s+Securities company\s+(.+?)"
                r"(?=\n\s*\(\s*\)|\n\s*Direct sale/purchase)",
                sec2, re.I | re.S
            )
            if english_broker:
                broker_name = clean_text(english_broker.group(1))

            direct_detail = extract_selected_detail(sec2, r"Direct sale/purchase")
            other_detail = extract_selected_detail(sec2, r"Other\s*\(please\s*specify\)")
            if direct_detail or other_detail:
                broker_name = direct_detail or other_detail

            biglot_match = re.search(r"\bBiglot\b\s*(.*)$", broker_name, re.I)
            if biglot_match:
                biglot = clean_text(biglot_match.group(1))
                broker_name = clean_text(broker_name[:biglot_match.start()])

            section_2_2 = extract_checked_labels(
                sec2,
                ["Commencement of status of a concert party",
                 "Termination of status of a concert party"]
            )
            section_2_3 = extract_checked_labels(
                sec2,
                ["Acquisition of a juristic person under Section 258",
                 "Termination of status of a juristic person under Section 258"]
            )

            report_purpose = extract_checked_labels(
                sec7,
                ["to file a report in accordance with Section 246",
                 "to amend or supplement Form 246-2",
                 "to file a report in accordance with Section 247"]
            )
            english_stock_options = [
                ("Common shares", r"Common(?:\s+shares)?"),
                ("Preferred shares", r"Preferred shares"),
            ]
            sec8_clean = clean_text(sec8)
            stock_types = ", ".join(
                name for name, pattern in english_stock_options if selected(pattern, sec8_clean)
            )
            convertible_types = extract_checked_labels(
                sec8,
                ["Warrants", "Convertible debentures (CD)",
                 "Transferable subscription rights (TSR)", "Derivative warrants (DW)"]
            )
            other_type = extract_selected_detail(sec8, r"Others\s*\(please\s*specify\)")

            section_10 = extract_checked_labels(
                sec10,
                ["concert party", "juristic person under Section 258",
                 "Commencement of status of concert party",
                 "Acquisition of a juristic person under Section 258",
                 "Termination of status of a concert party",
                 "Termination of status of a juristic person under Section 258"]
            )
            section_11 = "chain principle" if "Section 247" in report_purpose else ""
            section_12 = extract_checked_labels(
                sec12,
                ["will make a tender offer for all the securities of the business",
                 "will reduce its shareholdings in the business",
                 "has been granted a waiver from making the tender offer",
                 "is exempted from making a tender offer", "Others"]
            )

            sec4 = clean_text(section_between(text, 4, 5))
            highest_price = first_match(r"reporting\s+([0-9,.]+)\s+obligation", sec4, re.I)
            if not highest_price:
                highest_price = first_match(r"obligation\)\s*([0-9,.]+)\s*Baht", sec4, re.I)
            if not highest_price:
                price_match = re.search(r"([0-9,.]+)\s*Baht/Unit", sec4, re.I)
                highest_price = clean_text(price_match.group(1)) if price_match else ""
            highest_price_date = first_match(r"(\d{2}/\d{2}/\d{4})", sec4)
            reporter_name = first_match(
                r"5\.\s*Information about the reporting person\s*(.*?)\s*name\s*6\.", flat, re.I
            )
            contact_person = first_match(
                r"6\.\s*Person authorised to contact with the SEC\s*\(if\s*(.*?)\s*any\)\s*7\.", flat, re.I
            )

        result = {
            "source_row": source_row,
            "source_pdf_url": source_url,
            "source_reference_no": clean_text(source_reference),
            "reference_no": reference_no,
            "form_type": "246-2",
            "company_name": company_name,
            "security_symbol": security_symbol,
            "transaction_date": transaction_date,
            "transaction_type": transaction_type,
            "transaction_channel": transaction_channel,
            "broker_name": broker_name,
            "biglot": biglot,
            "section_2_2": section_2_2,
            "section_2_3": section_2_3,
            "submission_date": submission_date,
            "highest_price_90_days": highest_price,
            "highest_price_date": highest_price_date,
            "reporter_name": reporter_name,
            "contact_person": contact_person,
            "report_purpose": report_purpose,
            "section_8_1_stock_type": stock_types,
            "section_8_2_convertible_type": convertible_types,
            "section_8_3_other_type": other_type,
            "section_10": section_10,
            "section_11": section_11,
            "section_12": section_12,
            "reference_match": str(clean_text(source_reference) == reference_no) if source_reference else "",
            "extraction_status": "success",
            "error_message": "",
        }

        holding_names = [
            "before_units", "before_voting_rights", "before_percent",
            "transaction_units", "transaction_voting_rights", "transaction_percent",
            "after_units", "after_voting_rights", "after_percent",
        ]
        for prefix, values in (("common", common), ("preferred", preferred)):
            for name, value in zip(holding_names, values):
                result[f"{prefix}_{name}"] = value

        return result


def make_pdf_session() -> cffi_requests.Session:
    session = cffi_requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": VIEWMORE_URL,
        "Upgrade-Insecure-Requests": "1",
    })
    try:
        session.get(HOME_URL, timeout=30)
        warm = session.get(VIEWMORE_URL, timeout=30)
        print(f"Warm-up {VIEWMORE_URL} -> HTTP {warm.status_code}")
    except Exception as e:
        print(f"Warm-up warning: {e}")
    return session


def make_pdf_browser(download_folder: str) -> webdriver.Chrome:
    """เปิด Headless Chrome พร้อมปิด Automation Flag และตั้ง User-Agent ปกติ"""
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--window-size=1280,900")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
    chrome_options.add_experimental_option("useAutomationExtension", False)
    chrome_options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    chrome_options.add_experimental_option("prefs", {
        "download.default_directory": os.path.abspath(download_folder),
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True,
        "safebrowsing.enabled": True,
    })

    browser = webdriver.Chrome(options=chrome_options)
    browser.set_script_timeout(60)
    browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    })
    browser.execute_cdp_cmd("Browser.setDownloadBehavior", {
        "behavior": "allow",
        "downloadPath": os.path.abspath(download_folder),
        "eventsEnabled": True,
    })

    try:
        browser.get(VIEWMORE_URL)
        time.sleep(4)
        print(f"Browser warm-up title: {clean_text(browser.title)[:80]}")
    except Exception as e:
        print(f"Browser warm-up warning: {e}")

    return browser


FETCH_PDF_JS = """
const url = arguments[0];
const callback = arguments[arguments.length - 1];

fetch(url, { credentials: 'include' })
  .then(async (resp) => {
    const contentType = resp.headers.get('content-type') || '';
    const buf = await resp.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = '';
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
    }
    callback({
      ok: resp.ok,
      status: resp.status,
      contentType: contentType,
      base64: btoa(binary)
    });
  })
  .catch((err) => {
    callback({
      ok: false,
      status: 0,
      contentType: '',
      error: String(err)
    });
  });
"""


def download_pdf_with_browser(browser: webdriver.Chrome, pdf_url: str, download_folder: str) -> bytes:
    """ลองดึงผ่าน JS fetch() ภายในเบราว์เซอร์ก่อน และ fallback เป็นดาวน์โหลดไฟล์หากข้ามโดเมน"""
    res = browser.execute_async_script(FETCH_PDF_JS, pdf_url)

    if res and res.get("base64"):
        raw_bytes = base64.b64decode(res["base64"])
        if raw_bytes.startswith(b"%PDF"):
            return raw_bytes
        snippet = clean_text(raw_bytes[:300].decode("utf-8", errors="ignore"))
        raise RuntimeError(
            f"Browser fetch HTTP {res.get('status')} ({res.get('contentType')}): {snippet}"
        )

    if res and res.get("status", 0) != 0:
        raise RuntimeError(
            f"Browser fetch HTTP {res.get('status')} | {res.get('error', '')}"
        )

    # กรณี status == 0 (ข้ามโดเมนติด CORS) ให้สั่งเปิด URL ตรงเพื่อดาวน์โหลดไฟล์
    watch_dirs = [download_folder, os.path.expanduser("~/Downloads")]
    for d in watch_dirs:
        if os.path.isdir(d):
            for name in os.listdir(d):
                p = os.path.join(d, name)
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass

    browser.get(pdf_url)
    deadline = time.time() + SELENIUM_DOWNLOAD_TIMEOUT

    while time.time() < deadline:
        for d in watch_dirs:
            if not os.path.isdir(d):
                continue
            names = os.listdir(d)
            downloading = any(n.endswith((".crdownload", ".tmp")) for n in names)
            completed = [
                os.path.join(d, n)
                for n in names
                if not n.lower().endswith((".crdownload", ".tmp", ".htm", ".html"))
            ]
            if completed and not downloading:
                completed.sort(key=os.path.getmtime, reverse=True)
                for candidate in completed:
                    try:
                        with open(candidate, "rb") as f:
                            content = f.read()
                        if content.startswith(b"%PDF"):
                            try:
                                os.remove(candidate)
                            except OSError:
                                pass
                            return content
                    except (PermissionError, OSError):
                        continue
        time.sleep(0.5)

    page_snippet = clean_text(browser.title or "")
    raise TimeoutError(
        f"Chrome ดาวน์โหลด PDF ไม่สำเร็จภายใน {SELENIUM_DOWNLOAD_TIMEOUT} วินาที (title={page_snippet})"
    )


def main():
    if not os.path.exists(INPUT_CSV):
        print(f"ไม่พบไฟล์ต้นทาง: {INPUT_CSV}")
        sys.exit(1)

    target_raw = os.getenv("TARGET_SECURITIES", "BCP,BCPG,BBGI").strip()
    force_reextract = os.getenv("FORCE_REEXTRACT", "false").lower() == "true"
    max_files_env = os.getenv("MAX_FILES", "").strip()
    max_files = int(max_files_env) if max_files_env.isdigit() else None

    df_source = pd.read_csv(INPUT_CSV, dtype=str, encoding="utf-8-sig")
    required_cols = {"security", "pdf_url"}
    missing_cols = required_cols - set(df_source.columns)
    if missing_cols:
        raise ValueError(
            f"ไม่พบคอลัมน์ที่จำเป็นใน {INPUT_CSV}: {sorted(missing_cols)}"
        )

    security_normalized = df_source["security"].fillna("").str.strip().str.upper()
    pdf_available = df_source["pdf_url"].fillna("").str.strip().ne("")

    if target_raw.upper() in ("", "ALL", "NONE"):
        work = df_source[pdf_available].copy()
        selected_mode = "ทุกหลักทรัพย์"
    else:
        target_set = {s.strip().upper() for s in target_raw.split(",") if s.strip()}
        work = df_source[security_normalized.isin(target_set) & pdf_available].copy()
        selected_mode = f"เฉพาะ {sorted(target_set)}"

    if max_files is not None:
        work = work.head(max_files)

    selected_urls = set(work["pdf_url"].map(clean_text))
    print(
        f"โหมดการรัน: {selected_mode} | "
        f"พบ {len(work):,} แถวที่มี PDF จากทั้งหมด {len(df_source):,} แถว"
    )

    results = []
    completed_urls = set()

    if os.path.exists(OUTPUT_CSV) and not force_reextract:
        existing = pd.read_csv(OUTPUT_CSV, dtype=str, encoding="utf-8-sig")
        required_schema = {
            "source_pdf_url", "extraction_status",
            "biglot", "section_2_2", "section_2_3",
        }
        if required_schema.issubset(existing.columns):
            existing = existing[
                existing["source_pdf_url"].fillna("").map(clean_text).isin(selected_urls)
            ].copy()
            results = existing.to_dict("records")
            completed_urls = set(
                existing.loc[existing["extraction_status"] == "success", "source_pdf_url"].map(clean_text)
            )
            print(f"พบข้อมูลเดิม {len(existing):,} แถว; สำเร็จแล้ว {len(completed_urls):,} URL")

    pending_count = sum(1 for u in work["pdf_url"].map(clean_text) if u not in completed_urls)
    print(f"จำนวน PDF ที่ต้องดาวน์โหลดใหม่รอบนี้: {pending_count:,} ไฟล์")

    if pending_count > 0:
        pdf_session = make_pdf_session()
        browser = None
        use_browser_only = False
        browser_download_folder = tempfile.mkdtemp(prefix="sec_pdf_")
        total = len(work)

        try:
            for count, (source_index, row) in enumerate(work.iterrows(), start=1):
                pdf_url = clean_text(row["pdf_url"])
                source_reference = clean_text(row.get("doc_no", ""))

                if pdf_url in completed_urls:
                    continue

                try:
                    pdf_bytes = None
                    if not use_browser_only:
                        response = pdf_session.get(pdf_url, timeout=60)
                        if response.status_code == 200 and response.content.startswith(b"%PDF"):
                            pdf_bytes = response.content
                        elif response.status_code == 403 or not response.content.startswith(b"%PDF"):
                            print(f"SEC ตอบ HTTP {response.status_code}: สลับไปใช้ Headless Chrome")
                            use_browser_only = True

                    if pdf_bytes is None:
                        if browser is None:
                            browser = make_pdf_browser(browser_download_folder)
                        pdf_bytes = download_pdf_with_browser(browser, pdf_url, browser_download_folder)

                    parsed = parse_pdf(pdf_bytes, source_index, pdf_url, source_reference)
                    results = [item for item in results if clean_text(item.get("source_pdf_url")) != pdf_url]
                    results.append(parsed)
                    completed_urls.add(pdf_url)
                    print(f"[{count:,}/{total:,}] OK {parsed['reference_no']} {parsed['security_symbol']}")

                except Exception as error:
                    error_row = {column: "" for column in OUTPUT_COLUMNS}
                    error_row.update({
                        "source_row": source_index,
                        "source_pdf_url": pdf_url,
                        "source_reference_no": source_reference,
                        "extraction_status": "error",
                        "error_message": str(error)[:500],
                    })
                    results = [item for item in results if clean_text(item.get("source_pdf_url")) != pdf_url]
                    results.append(error_row)
                    print(f"[{count:,}/{total:,}] ERROR {source_reference}: {error}")

                if count % SAVE_EVERY == 0:
                    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
                    pd.DataFrame(results).reindex(columns=OUTPUT_COLUMNS).to_csv(
                        OUTPUT_CSV, index=False, encoding="utf-8-sig"
                    )
                    print(f"บันทึกผลลัพธ์ชั่วคราวแล้ว {len(results):,} แถว")

                time.sleep(random.uniform(*REQUEST_DELAY))

        finally:
            if browser is not None:
                browser.quit()
            shutil.rmtree(browser_download_folder, ignore_errors=True)

    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
    df_output = pd.DataFrame(results).reindex(columns=OUTPUT_COLUMNS)
    if not df_output.empty:
        df_output = df_output.drop_duplicates(subset=["source_pdf_url"], keep="last")
        df_output["source_row_num"] = pd.to_numeric(df_output["source_row"], errors="coerce")
        df_output = df_output.sort_values("source_row_num", na_position="last").drop(columns=["source_row_num"])

    df_output.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

    df_errors = df_output[df_output["extraction_status"] != "success"] if not df_output.empty else pd.DataFrame(columns=OUTPUT_COLUMNS)
    df_errors.to_csv(ERROR_CSV, index=False, encoding="utf-8-sig")

    success_count = int((df_output["extraction_status"] == "success").sum()) if not df_output.empty else 0
    print("-" * 60)
    print(f"บันทึกผลลัพธ์: {OUTPUT_CSV}")
    print(f"ทั้งหมด: {len(df_output):,} | สำเร็จ: {success_count:,} | ผิดพลาด: {len(df_errors):,}")


if __name__ == "__main__":
    main()

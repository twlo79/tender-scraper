#!/usr/bin/env python3
"""
政府標案每日爬蟲 v9
================================================================
收錄來源（16 個）：
  台北自來水處、國營台鐵、農業部 瑠公管理處
  郵局房地產出租、台北市財政局、國家住宅及都市更新中心
  國有財產署、政府採購網、教育部學產基金、台北市都發局
  國防部政治作戰局、土地銀行出租不動產、Google Alerts、台北市都市更新處
  新北市住都中心、臺北市住都中心

抓取策略：
  台北自來水處            requests + table tbody tr（CCMS 格式）
  國營台鐵               requests + CSS class / regex fallback
  農業部 瑠公管理處       requests + ul.commonList li parser
  郵局房地產出租           requests + table/list parser
  台北市財政局            requests + table tr（CCMS 格式）
  台北市都市更新處         requests + table tr（CCMS 新聞稿列表，靠 whitelist 篩標租）
  國家住宅及都市更新中心   requests + table/article + Claude fallback
  國有財產署              4 頁面 table parser（招標/地上權/停車/創業，篩北區分署）
  政府採購網              直接抓取 PCC 查詢頁（出租/標租 關鍵字，近 7 天招標公告）
  教育部學產基金           requests + table tbody tr（含日期格式驗證）+ Claude fallback
  台北市都發局            requests + table tr + Claude fallback
  國防部政治作戰局         requests + table tr + Claude fallback（眷村土地標租）
  土地銀行出租不動產       requests + table tr + Claude fallback

篩選架構（統一三層，設定於 SOURCES 每個來源）：
  regions   地區白名單 — 見 classify_location()；政府採購網看不出縣市的另列「地點不明」
  whitelist 關鍵字白名單 — 標題須含其中一詞
  blacklist 關鍵字黑名單 — 標題含任一詞則排除
  + is_within_date_window() — 公告日期在當月 ±1 個月內

環境變數（必填）：
  LINE_CHANNEL_TOKEN  LINE Channel Access Token

選填：
  ANTHROPIC_API_KEY   Claude API 金鑰（備援解析用）
  GITHUB_TOKEN        GitHub Personal Access Token（用於儲存 state）
  GITHUB_REPO         格式 owner/repo（例如 yourname/tender-scraper）
  STATE_FILE          本地備援路徑（預設 state.json）
"""

import json
import logging
import os
import re
import unicodedata
from base64 import b64decode, b64encode
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests

# ── 設定 ──────────────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
STATE_FILE = Path(os.getenv("STATE_FILE", SCRIPT_DIR / "state.json"))
DRY_RUN    = os.getenv("DRY_RUN", "false").lower() == "true"

# ── 全域篩選器（所有來源共用）────────────────────────────────────────────────
# whitelist：標題含任一詞才推播（空串列 = 不限）
# blacklist：標題含任一詞則丟棄（空串列 = 不排除）
# regions  ：標題或機關名稱含任一詞才推播（空串列 = 全台）
# date_window_days：公告日期距今 ±N 天內才推播（無法解析日期時放行）
# 地區開關：False＝全台都推（2026-12-30 起）；改回 True 就恢復只推雙北
# （regions 名單、台鐵只留臺北營業分處、國有財產署只留北區分署、「地點不明」清單都跟著這個開關）
TAIPEI_ONLY = False

GLOBAL_FILTER = {
    "whitelist": [
        "出租", "標租", "租賃", "招租", "徵租",
        "房地", "不動產", "標售", "廳舍", "地上物",
        "閒置空間", "公有土地", "招商", "承租",
    ],
    "blacklist": [
        "開標結果", "標租結果",
        "自動販賣機", "場地短期出租", "機械類標租", "共享雨傘",
        "新建工程", "統包工程", "物業管理", "專案管理", "保險",
        "清洗作業", "鑄鐵直管", "延性鑄鐵", "塗裝", "管線",
        "財物採購", "勞務採購",
        "自動櫃員機", "太陽光電", "太陽能光電", "焚紙爐",
        "販賣機", "飲料機", "食品機", "投幣式", "委託專業服務", "作業要點",
    ],
    "regions": ["台北", "臺北", "新北", "瑠公管理處",  # 瑠公管理處轄區皆在台北/新北
        # 雙北行政區；容易和外縣市撞名的保留「區」，中正/中山/信義/大同/大安不列
        "萬華", "內湖", "士林", "北投", "松山區", "文山區", "南港區",
        "板橋", "新莊", "新店", "土城", "蘆洲", "汐止", "鶯歌", "三峽", "淡水", "瑞芳",
        "五股", "林口", "深坑", "石碇", "坪林", "三芝", "八里", "平溪", "雙溪", "貢寮",
        "萬里", "烏來", "樹林區", "三重區", "中和區", "永和區", "泰山區", "金山區",
        "東北角", "北海岸"],  # 東北角含瑞芳、貢寮（也含宜蘭）；北海岸含石門（也含基隆）。機關名稱另見 TAIPEI_AGENCIES
}
# 停車場委託經營案的標題通常沒有「出租／標租」，過不了 whitelist，另外放行（黑名單與地區照常套用）
PARKING_OPERATION_RE = re.compile(r"停車.*(?:委託|委外|招標|公開徵求).*(?:經營|營運)|(?:委託|委外)(?:經營|營運).*停車")

# 社會住宅／出租住宅的物業管理、代管、招租委託案（2026-12-31 起要推）：
# 不受 whitelist 限制，也不受下面兩個黑名單詞限制；其他黑名單照常套用，一般大樓的物業管理仍擋掉
SOCIAL_HOUSING_RE = re.compile(
    r"包租代管|(?:社會住宅|社宅|出租住宅|租賃住宅).*(?:物業管理|事務管理|代管|招租|租賃住宅服務)")
SOCIAL_HOUSING_EXEMPT = {"物業管理", "委託專業服務"}

# ── 地點判斷（見 classify_location）──────────────────────────────────────────
# 標題寫明外縣市、又沒有雙北地名時不推（例：臺北營業分處也管新竹的土地）
OTHER_COUNTY_RE = re.compile(
    r"(?:基隆|桃園|新竹|[臺台]中|嘉義|[臺台]南|高雄)市|"
    r"(?:宜蘭|新竹|苗栗|彰化|南投|雲林|嘉義|屏東|花蓮|[臺台]東|澎湖|金門|連江)縣")
# 只寫「臺中」「花蓮」沒寫市／縣。容易和路名撞名，只在找不到任何雙北線索時才用
OTHER_COUNTY_LOOSE_RE = re.compile(
    r"基隆|桃園|新竹|苗栗|[臺台]中|彰化|南投|雲林|嘉義|[臺台]南|高雄|屏東|宜蘭|花蓮|[臺台]東|澎湖|金門|連江|馬祖")
# 名稱沒寫縣市、但位在雙北的機關 → 照一般標案推播
TAIPEI_AGENCIES = [
    "樂生醫院", "七星管理處", "北基管理處", "國家圖書館", "國父紀念館", "中正紀念堂",
    "國立臺灣大學", "國立臺灣科技大學", "國立臺灣師範大學", "國立政治大學",
]
# 名稱沒寫縣市、但位在外縣市的機關或地名 → 不推。看到新的「地點不明」機關就補進這兩份名單
OTHER_AGENCIES = [
    "雲嘉", "花東", "豐原", "馬公", "埔里", "日月潭", "西拉雅", "參山", "茂林", "東部海岸", "阿里山", "大鵬灣",
    "客家文化發展中心", "中興新村", "中部辦事處", "南區水資源", "陸軍專科學校", "臺灣體育運動大學",
    "國立聯合大學", "海洋科技博物館", "退除役官兵職業訓練中心",
]
# 只有這些來源會列「地點不明」：全國性、且抓得到機關名稱
UNKNOWN_LOCATION_SOURCES = ["政府採購網"]
DATE_WINDOW_DAYS = 10  # 公告日期距今 ±10 天

# ── 追蹤案件（每日進度匯報）──────────────────────────────────────────────────
# 指定案件獨立追蹤，不套 GLOBAL_FILTER（地區／白名單／黑名單）也不套日期窗：
# 任一來源的標題含 keywords 任一詞就算命中。比對前標題與關鍵字都經 _norm_title()
# （全半形統一、不分大小寫、去空白與標點）；國字與阿拉伯數字不會互換，所以「四段／4段」要分開寫。
# hint_keywords：不算命中，只在「今天抓到、日期窗內、第一次出現」時提示（例如批次公告可能含本案）。
# 每天併進 LINE 文字摘要（📌 追蹤案件），有新公告的案件另外多一張橘色卡片。結案後刪掉該筆即可。
# 關鍵字依據：2026-11-20 用 state.json 15 個版本＋sent_log 共 1,175 筆歷史標題實測，無誤中。
WATCHLIST = [
    {
        "name":     "全坤X101 社區商辦（臺北市都更處）",
        "short":    "全坤X101",
        "address":  "臺北市信義區信義路四段436號",
        "keywords": ["全坤X101", "信義路四段436", "信義路4段436"],
        "hint_keywords": [],
    },
    {
        "name":     "永吉段都更案店鋪、住宅（教育部學產基金）",
        "short":    "永吉段都更案",
        "address":  "臺北市信義區忠孝東路五段423巷7號",
        "keywords": ["永吉段都更", "忠孝東路五段423巷", "忠孝東路5段423巷"],
        # 曾設「學產房地公開標租」當提示，但教育部批次公告是全國性的、標題不寫地點，
        # 2026-11-20 誤提示了台中市西屯區的「114年第4批次」，已移除。
        # 永吉段第 1～3 次都是單獨公告且標題含「永吉段都更」，主關鍵字即可抓到。
        "hint_keywords": [],
    },
]

CONFIG = {
    "api_key":      os.getenv("ANTHROPIC_API_KEY", ""),
    "line_token":   os.getenv("LINE_CHANNEL_TOKEN", ""),
    "gh_token":     os.getenv("GITHUB_TOKEN", ""),
    "gh_repo":      os.getenv("GITHUB_REPO", ""),   # e.g. "yourname/tender-scraper"
    "claude_model": "claude-sonnet-4-6",
}

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger(__name__)

# ── 通用 HTTP ─────────────────────────────────────────────────────────────────

def get(url, **kwargs) -> requests.Response | None:
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20, **kwargs)
        r.encoding = r.apparent_encoding or "utf-8"
        return r
    except Exception as e:
        log.warning(f"GET 失敗 {url}：{e}")
        return None

# ── 說明文 / 導覽文過濾器（防 Claude fallback 誤抓）──────────────────────────
_JUNK_RE = re.compile(
    r"請至|查詢頁面|機關名稱輸入|洽詢電話|如有疑問|本頁面|回首頁|請點選|請選擇|資料來源|網頁更新"
)

def _is_junk(item: dict) -> bool:
    return bool(_JUNK_RE.search(item.get("title", "")))


def _safe_url(raw: str, base: str, fallback: str) -> str:
    """將 href 轉換成安全的絕對 URL，過濾 javascript: / empty / # 等無效 scheme。"""
    raw = (raw or "").strip()
    if not raw or raw.startswith(("javascript:", "#", "mailto:")):
        return fallback
    if raw.startswith("http"):
        return raw
    return urljoin(base, raw)

# ── 各網站精準 Parser ─────────────────────────────────────────────────────────

def parse_taipei_water() -> list[dict]:
    """台北自來水處：CCMS 系統 table tbody tr。
    欄位結構（每 td 含 data-title 屬性）：
      編號 | 標案名稱（含 <a> 連結） | 公告日期 | 開標日期 | 標案進度 | 開標結果
    注意：water.gov.taipei 目前有時 HTTP 403 host_not_allowed，視網路環境而定。
    """
    BASE = "https://www.water.gov.taipei"
    r = get(f"{BASE}/News.aspx?n=D2818696FF5048B8&sms=B6EE39DA23E072F5")
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for row in soup.select("table tbody tr"):
        tds = row.find_all("td")
        if not tds:
            continue
        td_map = {td.get("data-title", ""): td for td in tds}
        title_td = td_map.get("標案名稱") or td_map.get("標題") or td_map.get("主旨")
        if not title_td:
            title_td = next((td for td in tds if td.find("a", href=True)), None)
        if not title_td:
            continue
        a = title_td.find("a", href=True)
        if not a:
            continue
        title = a.get_text(strip=True)
        href  = a["href"]
        if not href.startswith("http"):
            href = urljoin(BASE, href)
        date_td = td_map.get("公告日期") or td_map.get("發布日期") or td_map.get("日期")
        dt = date_td.get_text(strip=True) if date_td else ""
        id_td = td_map.get("編號")
        case_id = id_td.get_text(strip=True) if id_td else ""
        if title and len(title) > 3:
            items.append({"id": case_id, "title": title, "date": dt, "url": href, "agency": "臺北自來水事業處"})
    log.info(f"  [台北自來水處] {len(items)} 筆")
    return items


def parse_tra() -> list[dict]:
    """國營台鐵：ul.tender-list li.rent-item 結構。
    div.item-name = 標題
    ul.item-info li[招標日期] = 招標日期 range（取開始日期）
    div.btn-box a = 詳細頁 URL
    """
    BASE = "https://www.railway.gov.tw"
    URL  = f"{BASE}/tra-tip-web/adr/rent-tender-1?&activePage=1"
    r = get(URL)
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for item in soup.select("ul.tender-list li.rent-item"):
        name_div = item.find("div", class_="item-name")
        if not name_div: continue
        title = name_div.get_text(strip=True)
        if len(title) < 5: continue
        dt = unit = ""
        for li in item.select("ul.item-info li"):
            txt = li.get_text(strip=True)
            if txt.startswith("招標日期："):
                # 取 range 起始日期（2026/06/05~2026/06/17 → 2026/06/05）
                dt = txt.replace("招標日期：", "").split("~")[0].split("－")[0].strip()
            elif txt.startswith("業管單位："):
                unit = txt.replace("業管單位：", "").strip()
        a = item.select_one("div.btn-box a[href]")
        href = urljoin(BASE, a["href"]) if a else URL
        items.append({"title": title, "date": dt, "url": href, "agency": unit})
    if TAIPEI_ONLY:   # 只保留臺北營業分處的標案
        items = [i for i in items if "臺北營業分處" in i.get("agency", "") + i.get("title", "")]
    log.info(f"  [國營台鐵] {len(items)} 筆（{'臺北營業分處' if TAIPEI_ONLY else '全台'}）")
    return items


def parse_ialgo() -> list[dict]:
    """農業部 瑠公管理處：ul.commonList li.commonList-item > a.newsItem"""
    BASE = "https://www.ialgo.nat.gov.tw"
    r = get(f"{BASE}/news/NewsPage3?a=10010")
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for li in soup.select("ul.commonList li.commonList-item"):
        a = li.find("a", class_="newsItem")
        if not a:
            continue
        href = a.get("href", "")
        if href and not href.startswith("http"):
            href = urljoin(BASE, href)
        title_div = a.find("div", class_="newsItem__content-title")
        title = title_div.get_text(strip=True) if title_div else a.get("title", "")
        date_span = a.find("span", class_="newsItem__meta-item")
        dt = date_span.get_text(strip=True) if date_span else ""
        if title and len(title) > 3:
            items.append({"title": title, "date": dt, "url": href})
    log.info(f"  [農業部 瑠公管理處] {len(items)} 筆")
    return items


def parse_post() -> list[dict]:
    """郵局房地產出租：ul.NewsList li a 結構。
    HTML: <a href="index.jsp?...news_no=N...">
            <span class="Date">115/06/04</span>
            <span class="Topic">公告標題<span class="label"></span></span>
            <p class="Thumbs">摘要...</p>
          </a>
    """
    BASE = "https://www.post.gov.tw/post/internet/Real_estate/"
    URL  = f"{BASE}index.jsp?ID=904"
    r = get(URL)
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for a in soup.select("ul.NewsList li a[href]"):
        date_span  = a.find("span", class_="Date")
        topic_span = a.find("span", class_="Topic")
        if not topic_span:
            continue
        # 移除 span.Topic 內的巢狀 span（例如 span.label 空白標籤）
        for nested in topic_span.find_all("span"):
            nested.decompose()
        title = topic_span.get_text(strip=True)
        if len(title) < 5:
            continue
        dt   = date_span.get_text(strip=True) if date_span else ""
        href = a["href"]
        full_href = href if href.startswith("http") else BASE + href
        items.append({"title": title, "date": dt, "url": full_href})
    log.info(f"  [郵局房地產出租] {len(items)} 筆")
    return items


def parse_taipei_dof() -> list[dict]:
    """台北市財政局：CCMS table tr。
    欄位：編號 | 標案名稱 | 公告日期(data-title) | 開標日期 | 標案進度 | 開標結果
    使用 data-title 定位「公告日期」欄，避免抓到最後欄「開標結果」。
    """
    r = get("https://dof.gov.taipei/News.aspx?n=DBCAF43864F42187&sms=148C417C1585EF00")
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for row in soup.select("table tbody tr, table tr"):
        a = row.find("a", href=True)
        tds = row.find_all("td")
        if not a or len(tds) < 2: continue
        title = a.get_text(strip=True)
        if len(title) < 4: continue
        href  = a["href"] if a["href"].startswith("http") else urljoin("https://dof.gov.taipei", a["href"])
        td_map = {td.get("data-title", ""): td for td in tds}
        date_td = td_map.get("公告日期") or td_map.get("發布日期") or td_map.get("日期")
        dt = date_td.get_text(strip=True) if date_td else ""
        # agency 帶「臺北市」：標題常寫「本市…」而不寫地名，否則會被 GLOBAL_FILTER regions 擋掉
        items.append({"title": title, "date": dt, "url": href, "agency": "臺北市財政局"})
    log.info(f"  [台北市財政局] {len(items)} 筆")
    return items


def parse_taipei_uro() -> list[dict]:
    """臺北市都市更新處「新聞稿」：CCMS 系統（與財政局、自來水處同一套），table tr，td 帶 data-title。
    都更處的標租案（如「本市都市更新處公告標租全坤X101社區商辦服務設施」）只發在新聞稿，
    不會出現在財政局標案列表。標題寫「本市」不寫地名，所以 agency 固定帶「臺北市」讓 regions 放行；
    一般都更新聞由 GLOBAL_FILTER whitelist（標租/出租/招租…）擋掉。
    """
    BASE = "https://uro.gov.taipei"
    URL  = f"{BASE}/News.aspx?n=3ADF6474408DA0C5&sms=78D644F2755ACCAA"
    r = get(URL)
    if not r: return []
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "lxml")
    items = []
    for row in soup.select("table tbody tr, table tr"):
        tds = row.find_all("td")
        if not tds:
            continue
        td_map = {td.get("data-title", ""): td for td in tds}
        title_td = td_map.get("標題") or td_map.get("主旨") or next((td for td in tds if td.find("a", href=True)), None)
        a = title_td.find("a", href=True) if title_td else None
        if not a:
            continue
        title = (a.get("title") or "").strip() or a.get_text(strip=True)
        if re.fullmatch(r"\(\w+\s*檔\)", title):  # 附件連結的 title 只有「(odt 檔)」，改用整格文字
            title = title_td.get_text(" ", strip=True)
        if len(title) < 5:
            continue
        href = a["href"] if a["href"].startswith("http") else urljoin(BASE + "/", a["href"])
        date_td = td_map.get("發布日期") or td_map.get("公告日期") or td_map.get("日期")
        if date_td:
            dt = date_td.get_text(strip=True)
        else:  # 沒有 data-title 時，從整列文字抓 yyyy-mm-dd / 民國 yyy-mm-dd
            m = re.search(r"\d{3,4}[-/.]\d{1,2}[-/.]\d{1,2}", row.get_text(" ", strip=True))
            dt = m.group(0) if m else ""
        items.append({"title": title, "date": dt, "url": href, "agency": "臺北市都市更新處"})
    log.info(f"  [台北市都市更新處] {len(items)} 筆")
    return items


def _site_cached_html(key: str, name: str, marker: str) -> str | None:
    """Make 代抓的網頁（pcc_cache/YYYY-MM-DD_HHmm_<key>.html），取今天或昨天最新一份。
    內容沒有 marker（錯誤頁、空檔）就當作沒有，改為直連。"""
    for d in (date.today() + timedelta(days=1), date.today(), date.today() - timedelta(days=1)):
        files = sorted(PCC_CACHE_DIR.glob(f"{d.isoformat()}*_{key}.html"))
        if files:
            html = files[-1].read_text(encoding="utf-8", errors="replace")
            if marker in html:
                log.info(f"  [{name}] 使用 Make 代抓的 {files[-1].name}")
                return html
            log.warning(f"  [{name}] {files[-1].name} 內容不對（{len(html)} 字），改為直連")
            return None
    return None


def parse_hurc() -> list[dict]:
    """國家住宅及都市更新中心：table 第 2 張（採購案號|類別|案名|業務單位|公告日期|截止日期|備註|領標資料）
    各 td 無 data-title，文字含欄位前綴如「案名XXX」「公告日期YYYY/MM/DD」，需 strip 前綴。
    """
    BASE = "https://www.hurc.org.tw"
    URL  = f"{BASE}/hurc/procurement"
    # 2026-12-30 起 GitHub Actions 連這個網站會逾時（台灣瀏覽器正常），優先讀 Make 代抓的 *_hurc.html
    html = _site_cached_html("hurc", "國家住宅及都市更新中心", "採購案號")
    if html is None:
        r = get(URL)
        if not r: return []
        html = r.text
    from bs4 import BeautifulSoup
    import re as _re
    soup = BeautifulSoup(html, "lxml")
    items = []
    tables = soup.find_all("table")
    # 採購資料表：第 2 張（index 1），欄位數 8
    data_table = next((t for t in tables if len(t.find_all("td")) > 0
                       and len(t.find("tr").find_all(["td","th"])) >= 6), None)
    if data_table:
        for row in data_table.find_all("tr"):
            tds = row.find_all("td")
            if len(tds) < 6:
                continue
            # tds[0] = 採購案號（含前綴）, tds[2] = 案名（含前綴）, tds[4] = 公告日期（含前綴）
            raw_id = tds[0].get_text(strip=True)
            case_id = _re.sub(r"^採購案號", "", raw_id).strip()
            raw_title = tds[2].get_text(strip=True)
            title = _re.sub(r"^案名", "", raw_title).strip()
            if len(title) < 5:
                continue
            raw_date = tds[4].get_text(strip=True)
            dt = _re.sub(r"^公告日期", "", raw_date).strip()
            a = tds[2].find("a", href=True)
            if a:
                href = a["href"]
                href = href if href.startswith("http") else urljoin(BASE, href)
                if href.startswith("javascript"):
                    href = URL
            else:
                href = URL
            # 案號帶進 id：流標後「第二次招標」會沿用同一案名重新公告，
            # 但案號會多一個 -1／-2 尾碼（如 115B-043 → 115B-043-1），
            # 靠案號才能正確判斷是新公告而非舊案重複，不能只比對案名。
            items.append({"id": case_id, "title": title, "date": dt, "url": href})
    # fallback Claude
    if not items:
        items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "國家住宅及都市更新中心", BASE)
    log.info(f"  [國家住宅及都市更新中心] {len(items)} 筆")
    return items


def _parse_announce_list(url: str, base: str, name: str, agency: str, html: str | None = None) -> list[dict]:
    """通用公告列表 parser（給沒有固定 selector 的來源用）：
    找每個文字 ≥6 字的 <a href>，往上最多 4 層找同一列（tr/li/div/article）裡的日期；
    有日期才收（導覽列、頁尾連結沒有日期，會自然被排除）。都抓不到再交給 Claude fallback。
    agency 帶市名：住都中心的案名常寫「本中心」「OO社宅」而不寫台北／新北，否則會被 regions 擋掉。
    """
    if html is None:
        r = get(url)
        if not r: return []
        html = r.text
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if len(title) < 6 or title in seen:
            continue
        row, dt = a, ""
        for _ in range(4):
            row = row.parent
            if row is None or row.name in ("body", "html"):
                break
            found = _extract_dates(row.get_text(" ", strip=True))
            if found:
                dt = found[0].isoformat()
                break
        if not dt:
            continue
        item = {"title": title, "date": dt, "url": _safe_url(a["href"], base, url), "agency": agency}
        if _is_junk(item):
            continue
        seen.add(title)
        items.append(item)
    if not items:
        items = [dict(i, agency=agency)
                 for i in parse_with_claude_fallback(soup.get_text("\n")[:8000], name, base)
                 if not _is_junk(i)]
    log.info(f"  [{name}] {len(items)} 筆")
    return items


def parse_nthurc() -> list[dict]:
    """新北市住宅及都市更新中心：招標公告列表（結構未實測，用通用 parser）。"""
    return _parse_announce_list(
        "https://www.nthurc.org.tw/procurement/previous/announcements",
        "https://www.nthurc.org.tw", "新北市住都中心", "新北市住都中心")


def parse_thurc() -> list[dict]:
    """臺北市住宅及都市更新中心：採購公告 kind=1（結構未實測，用通用 parser）。"""
    return _parse_announce_list(
        "https://thurc.org.taipei/ThurcTaipei/Portal/Procurement?kind=1",
        "https://thurc.org.taipei", "臺北市住都中心", "臺北市住都中心",
        _site_cached_html("thurc", "臺北市住都中心", "<a "))   # GitHub 直連常逾時


# 國有財產署 4 個類別頁面（北區分署）
# 表格欄位：單位 | 年度 | 批號 | 種類 | 公告日期 | 開標日期 | 觀看人數
FNP_PAGES = [
    {"cat": "招標公告",   "url": "https://esvc.fnp.gov.tw/rtMsg?svcId=5eafac8df8c649ba9cf62a591e44223c"},
    {"cat": "地上權設定", "url": "https://esvc.fnp.gov.tw/tenderSetSuperficies?svcId=f6c87d65ebc84e988b4d245777d83a81"},
    {"cat": "停車場",     "url": "https://esvc.fnp.gov.tw/parkingMsg?svcId=a211eb824d6841d598fc784fb44ba962"},
    {"cat": "創業租賃",   "url": "https://esvc.fnp.gov.tw/crtMsg?svcId=ecc2694bdf6144e298053cb2a9f2460f"},
]
FNP_TARGET_UNIT = "北區分署" if TAIPEI_ONLY else ""   # 空字串＝全部分署
FNP_BASE = "https://esvc.fnp.gov.tw"


def parse_fnp() -> list[dict]:
    """國有財產署：抓取 4 個類別頁面，篩選北區分署的招標公告。
    HTML 結構：a.message-flex > span.title-message + p.form-height
    msgId 從 onclick="showInfomation('xxx')" 提取。
    """
    from bs4 import BeautifulSoup

    all_items = []
    for page in FNP_PAGES:
        r = get(page["url"])
        if not r:
            log.warning(f"  [國有財產署/{page['cat']}] 連線失敗")
            continue

        soup  = BeautifulSoup(r.text, "lxml")
        count = 0
        base_path = page["url"].split("?")[0]  # e.g. .../tenderSetSuperficies

        for a in soup.select("a.message-flex"):
            # 提取欄位（label → value）
            labels = [s.get_text(strip=True) for s in a.select("span.title-message")]
            values = [p.get_text(strip=True) for p in a.select("p.form-height")]
            fields = dict(zip(labels, values))

            unit = fields.get("單位", "")
            if not unit or FNP_TARGET_UNIT not in unit:
                continue

            year    = fields.get("年度", "")
            batch   = fields.get("批號", "")
            kind    = fields.get("種類", page["cat"])
            pub_dt  = fields.get("公告日期", "")
            open_dt = fields.get("開標日期", "")

            # 從 onclick 取 msgId，組成詳細頁 URL
            onclick = a.get("onclick", "")
            m = re.search(r"showInfomation\('([^']+)'\)", onclick)
            msg_id  = m.group(1) if m else ""
            url = f"{base_path}/showInfomation?msgId={msg_id}" if msg_id else page["url"]

            title = f"【{page['cat']}】{unit} {year}年第{batch}批 {kind} 公告:{pub_dt} 開標:{open_dt}"
            all_items.append({"id": msg_id, "title": title, "date": pub_dt, "url": url, "agency": "國有財產署"})
            count += 1

        log.info(f"  [國有財產署/{page['cat']}] {count} 筆")

    log.info(f"  [國有財產署] 合計 {len(all_items)} 筆（4 類別，{FNP_TARGET_UNIT or '全部分署'}）")
    return all_items


class PccBlocked(RuntimeError):
    """PCC 回傳 WAF 封鎖頁（2026-11-19 起 GitHub Actions 的 IP 全部被擋，回 500 + "Web Page Blocked!"）。"""


PCC_HEADERS = {
    # 完整的瀏覽器標頭：舊版 UA 少了 "(KHTML, like Gecko)"，也沒有 Sec-Fetch-*，容易被 WAF 的 bot 特徵碼命中
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_PCC_SESS: requests.Session | None = None

def _pcc_session() -> requests.Session:
    """同一次執行共用一個 session：先開查詢頁拿 cookie，之後的查詢帶 Referer，模擬真人操作。
    設了環境變數 PCC_PROXY（例如 http://user:pass@host:port，需為台灣／非雲端 IP）就只有 PCC 走這個 proxy。"""
    global _PCC_SESS
    if _PCC_SESS is None:
        _PCC_SESS = requests.Session()
        _PCC_SESS.headers.update(PCC_HEADERS)
        proxy = os.getenv("PCC_PROXY", "").strip()
        if proxy:
            _PCC_SESS.proxies.update({"http": proxy, "https": proxy})
            log.info("  [政府採購網] 經由 PCC_PROXY 連線")
        try:
            _PCC_SESS.get("https://web.pcc.gov.tw/opas/arpam/public/readArpam", timeout=30, verify=False)
        except Exception as e:
            log.info(f"  [政府採購網] 預先開啟查詢頁失敗（不影響後續）：{e}")
    return _PCC_SESS


def _pcc_waf_blocked(r: requests.Response) -> bool:
    # 封鎖頁約 38KB，標記字串在大段內嵌 CSS 之後，所以要搜全文
    return "Web Page Blocked" in r.text or "The URL you requested has been blocked" in r.text


PCC_CACHE_DIR = Path(__file__).parent / "pcc_cache"
PCC_WARNINGS: list[str] = []   # 本次執行的截斷等警告，會顯示在每日摘要
PCC_CACHE_KEYS = {"出租": "rent", "標租": "lease"}

def _pcc_cached_html(keyword: str) -> str | None:
    """Make.com 先代抓 PCC 查詢結果頁，存成 pcc_cache/YYYY-MM-DD_HHmm_rent.html／_lease.html 再觸發 workflow
    （GitHub Actions 的雲端 IP 從 2026-11-19 起被 PCC 防火牆封鎖）。
    有今天或昨天（台灣與 UTC 日期可能差一天）的檔案就直接解析，不連 PCC。"""
    key = PCC_CACHE_KEYS.get(keyword)
    if not key:
        return None
    # 檔名可帶時分（YYYY-MM-DD_HHmm_rent.html），同一天重跑不會撞名；取最新一份
    for d in (date.today() + timedelta(days=1), date.today(), date.today() - timedelta(days=1)):
        files = sorted(PCC_CACHE_DIR.glob(f"{d.isoformat()}*_{key}.html"))
        if files:
            f = files[-1]
            log.info(f"  [政府採購網/財物出租/{keyword}] 使用 Make 代抓的 {f.name}")
            return f.read_text(encoding="utf-8", errors="replace")
    log.info(f"  [政府採購網/財物出租/{keyword}] 沒有 Make 代抓的檔案，改為直連 PCC")
    return None


_ARPAM_DEBUGGED = False

def _arpam_debug(keyword: str, start: str, end: str):
    """（只在 DRY_RUN 執行，每次 run 一次）PCC 查詢失敗時，印出錯誤頁內容並換參數組合重試，找出哪個參數讓它 500。"""
    global _ARPAM_DEBUGGED
    if _ARPAM_DEBUGGED:
        return
    _ARPAM_DEBUGGED = True
    from bs4 import BeautifulSoup
    BASE = "https://web.pcc.gov.tw/opas/arpam/public/readArpam"
    q    = requests.utils.quote(keyword)
    s_   = start.replace("/", "%2F")
    e_   = end.replace("/", "%2F")
    roc  = lambda d: f"{int(d[:4]) - 1911}{d[4:]}".replace("/", "%2F")
    variants = [
        ("無參數（查詢頁本身）", BASE),
        ("只帶關鍵字",           f"{BASE}?searchAssetsName={q}"),
        ("關鍵字＋日期（無 rowsPerPage）", f"{BASE}?searchAssetsName={q}&searchBeginNoticeDate={s_}&searchEndNoticeDate={e_}"),
        ("現行完整參數",         f"{BASE}?searchAssetsName={q}&searchBeginNoticeDate={s_}&searchEndNoticeDate={e_}&pageModel.rowsPerPage=100"),
        ("日期改民國年",         f"{BASE}?searchAssetsName={q}&searchBeginNoticeDate={roc(start)}&searchEndNoticeDate={roc(end)}&pageModel.rowsPerPage=100"),
        ("rowsPerPage=10",       f"{BASE}?searchAssetsName={q}&searchBeginNoticeDate={s_}&searchEndNoticeDate={e_}&pageModel.rowsPerPage=10"),
        ("舊入口 prkms 首頁",     "https://web.pcc.gov.tw/prkms/tender/common/basic/readTenderBasic"),
    ]
    log.info("  [PCC DEBUG] ===== 政府採購網診斷開始 =====")
    sess = _pcc_session()
    for label, url in variants:
        try:
            r = sess.get(url, timeout=30, verify=False)
            r.encoding = "utf-8"
            soup = BeautifulSoup(r.text, "lxml")
            title = soup.title.get_text(strip=True) if soup.title else ""
            table = soup.find("table", id="displayTagTableId")
            rows  = len(table.find_all("tr")) if table else 0
            log.info(f"  [PCC DEBUG] {label}: HTTP {r.status_code}｜{len(r.text)} bytes｜title={title[:60]}｜"
                     f"displayTagTableId={'有' if table else '無'}（{rows} 列）｜最終網址={r.url[:120]}")
            if r.status_code >= 400 or not table:
                txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
                log.info(f"  [PCC DEBUG]   內文前 400 字：{txt[:400]}")
            if label.startswith("無參數"):
                for f in soup.find_all("form"):
                    names = [i.get("name") for i in f.find_all(["input", "select"]) if i.get("name")]
                    log.info(f"  [PCC DEBUG]   form action={f.get('action')} method={f.get('method')} 欄位={names[:30]}")
        except Exception as e:
            log.info(f"  [PCC DEBUG] {label}: 例外 {e}")
    log.info("  [PCC DEBUG] ===== 政府採購網診斷結束 =====")


def _arpam_fetch_keyword(keyword: str, start: str, end: str) -> list[dict]:
    """抓取政府電子採購網「財物出租查詢」（非招標查詢）單一關鍵字的查詢結果。
    2026-09-22 用真實查詢結果確認根因：舊版打的是「招標查詢」（/prkms/tender/...），
    給工程/財物/勞務採購用；公有不動產出租不會走這個招標流程公告，兩個關鍵字
    「出租」「標租」在那邊查詢連續 18 天都是 0 筆。真正該打的是「財物出租查詢」
    （/opas/arpam/public/readArpam），是全國機關即時更新的不動產出租公告彙整，
    同一天窗口內就查到教育部、國防部政治作戰局、新北市政府等雙北相關案件。
    """
    from bs4 import BeautifulSoup
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    BASE = "https://web.pcc.gov.tw"
    URL  = (
        f"{BASE}/opas/arpam/public/readArpam"
        f"?searchAssetsName={requests.utils.quote(keyword)}"
        f"&searchBeginNoticeDate={start.replace('/', '%2F')}"
        f"&searchEndNoticeDate={end.replace('/', '%2F')}"
        f"&pageModel.rowsPerPage=100"
    )
    html = _pcc_cached_html(keyword)
    if html is not None:
        if "Web Page Blocked" in html or "The URL you requested has been blocked" in html:
            raise PccBlocked("Make 抓回來的也是 PCC 防火牆（WAF）封鎖頁，Make 的 IP 也被擋")
    else:
        try:
            sess = _pcc_session()
            r = sess.get(URL, timeout=30, verify=False,
                         headers={"Referer": f"{BASE}/opas/arpam/public/readArpam", "Sec-Fetch-Site": "same-origin"})
            # 此站回應一律為 UTF-8；r.apparent_encoding 對中文內容偶爾誤判成其他編碼，
            # 會讓同一筆案子在不同次抓取產生亂碼標題，連帶讓 item_key() 去重比對失效
            # （亂碼版與正常版視為兩筆不同案子）。固定寫死，不再猜測。
            r.encoding = "utf-8"
            if _pcc_waf_blocked(r):
                raise PccBlocked(f"被 PCC 防火牆（WAF）擋下 HTTP {r.status_code}"
                                 f"（{'經 PCC_PROXY' if os.getenv('PCC_PROXY') else '直連，雲端 IP 可能被封鎖'}）")
            r.raise_for_status()
        except PccBlocked:
            raise
        except Exception as e:
            log.warning(f"  [政府採購網/財物出租/{keyword}] 連線失敗：{e}")
            if DRY_RUN:
                _arpam_debug(keyword, start, end)
            return []
        html = r.text

    soup  = BeautifulSoup(html, "lxml")
    items = []

    table = soup.find("table", id="displayTagTableId")
    if table:
        body = table.find("tbody") or table
        for row in body.find_all("tr"):
            tds = row.find_all("td")
            if len(tds) < 7:
                continue
            agency   = tds[1].get_text(strip=True)
            case_no  = tds[2].get_text(strip=True)
            round_no = tds[3].get_text(strip=True)   # 公告次數
            title    = tds[4].get_text(strip=True)
            if len(title) < 5:
                continue
            date_str = tds[5].get_text(strip=True)
            # 檢視連結是下拉選單的 <option value="formViewNew(PK,狀態);">，取 PK 組出詳情頁網址。
            # 瀏覽器實際連結會多帶 _csrf 與整組查詢條件（如 searchAssetsName、日期區間），
            # 但 _csrf 是綁定使用者當下 session 的一次性 token，換一個瀏覽器/session 打開必定
            # 不吻合；而我們自己送出的查詢請求本身就是不帶 _csrf 的 GET 也能正常取得結果，
            # 顯示此站對 GET 並未強制驗證 CSRF（Spring Security 預設只保護會變更狀態的方法）。
            # 因此這裡不試圖偽造 _csrf，但比照瀏覽器連結多帶回原查詢條件，盡量提高相容性。
            option = tds[6].find("option", value=re.compile(r"^formViewNew\("))
            m = re.search(r"formViewNew\((\d+)", option["value"]) if option else None
            pk  = m.group(1) if m else ""
            if pk:
                url = (
                    f"{BASE}/opas/arpam/public/readOneArpamDetailOld?pk={pk}"
                    f"&searchAssetsName={requests.utils.quote(keyword)}"
                    f"&searchBeginNoticeDate={start.replace('/', '%2F')}"
                    f"&searchEndNoticeDate={end.replace('/', '%2F')}"
                    f"&pageModel.rowsPerPage=100"
                )
            else:
                url = URL
            items.append({"id": f"{agency}|{case_no}|{round_no}", "title": title, "date": date_str, "url": url, "agency": agency})

    if not items and CONFIG["api_key"]:
        items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "政府採購網", BASE)

    log.info(f"  [政府採購網/財物出租/{keyword}] {len(items)} 筆")

    # 網頁寫「共有 N 筆資料」；超過每頁筆數（rowsPerPage）時，較舊的案子會被截掉
    m_total = re.search(r"共有\s*<span[^>]*>\s*(\d+)\s*</span>\s*筆", html)
    if m_total and int(m_total.group(1)) > len(items):
        total = int(m_total.group(1))
        msg = (f"只取得 {len(items)}/{total} 筆，較舊的 {total - len(items)} 筆被每頁上限截掉"
               f"（Make 網址的 pageModel.rowsPerPage 要調大，或縮短查詢天數）")
        log.warning(f"  [政府採購網/財物出租/{keyword}] ⚠️ {msg}")
        PCC_WARNINGS.append(f"{keyword}：{msg}")
    return items


def _pcc_parking_tenders() -> list[dict]:
    """政府採購網「招標查詢」的停車場案（委託經營等），只讀 Make 代抓的 pcc_cache/*_parking.html。
    這類案件走一般招標公告，「財物出租查詢」查不到。沒有檔案就略過，不直連（雲端 IP 會被擋）。
    ⚠️ 欄位位置尚未用真實檔案驗證，第一次有檔案時要核對 log 的筆數與標題。
    """
    from bs4 import BeautifulSoup
    BASE = "https://web.pcc.gov.tw"
    files: list[Path] = []
    for d in (date.today() + timedelta(days=1), date.today(), date.today() - timedelta(days=1)):
        files = sorted(PCC_CACHE_DIR.glob(f"{d.isoformat()}*_parking.html"))
        if files:
            break
    if not files:
        return []
    html = files[-1].read_text(encoding="utf-8", errors="replace")

    def warn(msg: str):
        log.warning(f"  [政府採購網/招標/停車] ⚠️ {msg}")
        PCC_WARNINGS.append(f"停車：{msg}")

    if "Web Page Blocked" in html or "The URL you requested has been blocked" in html:
        warn("Make 抓回來的是防火牆封鎖頁")
        return []
    table = BeautifulSoup(html, "lxml").find("table", id="tpam")
    if not table:
        warn(f"{files[-1].name} 找不到結果表格（id=tpam），網址或版面可能不對")
        return []

    items = []
    rows  = [tr for tr in table.find_all("tr") if len(tr.find_all("td")) >= 7]
    for tr in rows:
        tds  = tr.find_all("td")
        cell = tds[2]   # 項次｜機關名稱｜標案案號＋名稱｜傳輸次數｜招標方式｜採購性質｜公告日期｜截止投標…
        m    = re.search(r"""pageCode2Img\(\s*["'](.+?)["']\s*\)""", str(cell))   # 案名由 JS 印出
        a    = cell.find("a", href=True) or tr.find("a", href=True)
        for s in cell.find_all("script"):
            s.decompose()
        title = m.group(1).strip() if m else (a.get_text(strip=True) if a else "")
        if len(title) < 5:
            continue
        case_no  = next(iter(cell.get_text("\n", strip=True).split("\n")), "").strip()
        round_no = "".join(re.findall(r"\d+", tds[3].get_text())[:1])
        dt = next((x.group(0) for td in tds[4:] if (x := re.search(r"1\d{2}/\d{1,2}/\d{1,2}", td.get_text()))), "")
        items.append({"id": f"tender|{tds[1].get_text(strip=True)}|{case_no}|{round_no}", "title": title, "date": dt,
                      "url": _safe_url(a["href"] if a else "", BASE, BASE), "agency": tds[1].get_text(strip=True)})
    if rows and not items:
        warn(f"表格有 {len(rows)} 列但解析不到標題，版面可能不同")
    log.info(f"  [政府採購網/招標/停車] {files[-1].name}：{len(items)} 筆")
    return items


def parse_pcc() -> list[dict]:
    """政府採購網「財物出租查詢」：以「出租」和「標租」為關鍵字查詢近 ±10 天公告，合併去重。"""
    today = date.today()
    # PCC_BACKFILL_DAYS：來源中斷後補抓用（例如 30），只放寬查詢區間；推播仍受 DATE_WINDOW_DAYS 日期窗限制
    back  = max(DATE_WINDOW_DAYS, int(os.getenv("PCC_BACKFILL_DAYS", "0") or 0))
    start = (today - timedelta(days=back)).strftime("%Y/%m/%d")
    end   = today.strftime("%Y/%m/%d")

    all_items: list[dict] = []
    blocked: PccBlocked | None = None
    for kw in ["出租", "標租"]:
        try:
            all_items.extend(_arpam_fetch_keyword(kw, start, end))
        except PccBlocked as e:
            log.warning(f"  [政府採購網/財物出租/{kw}] ❌ {e}")
            if DRY_RUN:
                _arpam_debug(kw, start, end)
            blocked = e
    if blocked and not all_items:
        raise blocked   # 讓每日摘要顯示「⚠️ 被 PCC 防火牆擋下」，而不是看起來正常的「共 0 筆」

    try:
        all_items.extend(_pcc_parking_tenders())
    except Exception as e:   # 附加來源，失敗不能拖累出租／標租
        log.warning(f"  [政府採購網/招標/停車] 解析失敗：{e}")

    # 按案號＋案名去重（兩個 keyword 查詢可能重疊）
    seen: set[str] = set()
    items: list[dict] = []
    for i in all_items:
        key = re.sub(r"\s+", "", i.get("id", "") + i.get("title", ""))
        if key not in seen:
            seen.add(key)
            items.append(i)

    log.info(f"  [政府採購網] 合計 {len(items)} 筆（去重後）")
    return items


def parse_moe_xuechan() -> list[dict]:
    """教育部學產基金：標租不動產公告（CCMS 系統，結構同台北市財政局）。
    注意：部分雲端環境 IP 被 WAF 封鎖，GitHub Actions runner 可正常存取。
    """
    BASE = "https://depart.moe.edu.tw"
    URL  = f"{BASE}/ed4100/News.aspx?n=D62A8AE8773C5F8A&sms=4FEEAAFFCFBA1F3D"
    r = get(URL)
    if not r:
        return []
    from bs4 import BeautifulSoup
    soup  = BeautifulSoup(r.text, "lxml")
    items = []
    for row in soup.select("table tbody tr, table tr"):
        tds = row.find_all("td")
        if len(tds) < 2:
            continue
        a = row.find("a", href=True)
        if not a:
            continue
        title = a.get_text(strip=True)
        if len(title) < 5:
            continue
        # 相對網址要以「列表頁網址」為基準：站台在 /ed4100/ 子目錄底下，
        # 用網域根目錄當基準會變成 depart.moe.edu.tw/News_Content.aspx（少了 /ed4100/，打不開）
        href = _safe_url(a["href"], URL, URL)
        # 日期欄位可能在第一欄（發布時間）或最後一欄，視站方表格版本而定；
        # 優先採用第一欄，格式不符再退回最後一欄（改版曾在最後一欄放「公告單位」而非日期）。
        dt = tds[0].get_text(strip=True)
        if not re.search(r"\d{2,4}[/.\-年]\d{1,2}", dt):
            dt = tds[-1].get_text(strip=True)
        # 兩欄皆不含日期格式的列，才視為橫幅廣告、宣傳文字並跳過
        if dt and not re.search(r"\d{2,4}[/.\-年]\d{1,2}", dt):
            continue
        # 結構同台北市財政局（CCMS），若有 data-title="編號" 一併取，供二次招標判斷用
        id_td = {td.get("data-title", ""): td for td in tds}.get("編號")
        case_id = id_td.get_text(strip=True) if id_td else ""
        items.append({"id": case_id, "title": title, "date": dt, "url": href, "agency": "教育部學產基金"})
    if not items:
        items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "教育部學產基金", BASE)
    log.info(f"  [教育部學產基金] {len(items)} 筆")
    return items


def parse_taipei_udd() -> list[dict]:
    """台北市都市發展局：不動產標售租公告。
    2026-09-22 用真實 HTML 核對後確認：頁面是 Bootstrap div 卡片列表（div.list-card），
    完全沒有 <table> 元素，舊版 table tr 選擇器永遠比對 0 筆、整批回退給 Claude fallback，
    非近期改版所致，是選擇器假設一開始就與實際頁面結構不符。
    每張卡片：標題 <a href> 在第一欄，日期在最後一欄巢狀 <span> 內（如「115/06/29」）。
    """
    BASE = "https://udd.gov.taipei"
    URL  = f"{BASE}/events/psxwq1j"
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        r = requests.get(URL, headers=HTTP_HEADERS, timeout=20, verify=False)
        r.encoding = r.apparent_encoding or "utf-8"
    except Exception as e:
        log.warning(f"GET 失敗 {URL}：{e}")
        return []
    from bs4 import BeautifulSoup
    soup  = BeautifulSoup(r.text, "lxml")
    items = []
    for card in soup.select("div.list-card"):
        a = card.find("a", href=True)
        if not a:
            continue
        title = a.get_text(strip=True)
        if len(title) < 8:
            continue
        raw = a["href"]
        href = raw if raw.startswith("http") else urljoin(BASE, raw)
        # 日期在卡片最後一個含日期格式的巢狀 <span> 內
        dt = ""
        for sp in reversed(card.find_all("span")):
            text = sp.get_text(strip=True)
            if re.search(r"\d{2,4}[/.\-年]\d{1,2}", text):
                dt = text
                break
        items.append({"title": title, "date": dt, "url": href, "agency": "台北市都發局"})
    if not items:
        items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "台北市都發局", BASE)
    log.info(f"  [台北市都發局] {len(items)} 筆")
    return items



def parse_gpwd() -> list[dict]:
    """國防部政治作戰局：國軍老舊眷村標租專區（div 卡片列表，非 table 結構）。
    兩個子頁面皆用同一套版型（p.newslist_title 卡片），一併抓取：
      cnid=609（土地標租——跨縣市彙總 PDF 公告）
      cnid=695（社會住宅招租資訊——逐案公告，含地址）
    舊版程式只抓 cnid=609 且用 table 選擇器比對，但兩頁皆非 <table> 結構，
    一直比對不到任何列，整批回退給 Claude fallback，此為 2026-09-22 用真實
    HTML 核對後確認的根因，非站方近期改版所致，是選擇器假設一開始就錯誤。
    """
    BASE = "https://gpwd.mnd.gov.tw"
    items = []
    for cnid in ("609", "695"):
        URL = f"{BASE}/Publish.aspx?cnid={cnid}"
        r = get(URL)
        if not r:
            continue
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(r.text, "lxml")
        page_items = []
        for p_title in soup.select("p.newslist_title"):
            a = p_title.find("a", href=True)
            if not a:
                continue
            title = a.get_text(strip=True)
            if len(title) < 5:
                continue
            href = a["href"] if a["href"].startswith("http") else urljoin(BASE, a["href"])
            # 日期在同一張卡片的下一個 <p><span class="date_font">上稿日期：114/11/04</span></p>
            info_p = p_title.find_next_sibling("p")
            date_span = info_p.find("span", class_="date_font") if info_p else None
            dt = re.sub(r"^上稿日期[：:]\s*", "", date_span.get_text(strip=True)) if date_span else ""
            page_items.append({"title": title, "date": dt, "url": href, "agency": "國防部政治作戰局"})
        if not page_items:
            page_items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "國防部政治作戰局", BASE)
        items.extend(page_items)
    log.info(f"  [國防部政治作戰局] {len(items)} 筆")
    return items


def parse_landbank() -> list[dict]:
    """土地銀行：出租不動產公告。
    採 table tbody tr / article 模式，失敗時 Claude fallback。
    """
    BASE = "https://www.landbank.com.tw"
    URL  = f"{BASE}/Bulletin/RentRealty"
    r = get(URL)
    if not r:
        return []
    from bs4 import BeautifulSoup
    soup  = BeautifulSoup(r.text, "lxml")
    items = []
    for row in soup.select("table tbody tr, table tr, .bulletin-item, .list-item, article"):
        a   = row.find("a", href=True)
        tds = row.find_all("td")
        if not a:
            continue
        title = a.get_text(strip=True)
        if len(title) < 5:
            continue
        href = a["href"] if a["href"].startswith("http") else urljoin(BASE, a["href"])
        dt   = tds[-1].get_text(strip=True) if tds else ""
        items.append({"title": title, "date": dt, "url": href, "agency": "土地銀行"})
    if not items:
        items = parse_with_claude_fallback(soup.get_text("\n")[:8000], "土地銀行出租不動產", BASE)
    log.info(f"  [土地銀行出租不動產] {len(items)} 筆")
    return items


GOOGLE_ALERT_FEEDS = [
    "https://www.google.com/alerts/feeds/00230163369583510097/4665050306916176700",   # 公開標租 台北 OR 新北
    "https://www.google.com/alerts/feeds/00230163369583510097/12652254315385751271",  # 標租公告 site:gov.tw
]


def parse_google_alerts() -> list[dict]:
    """Google Alerts RSS：合併兩個 Alert 的 Atom feed。
    使用內建 xml.etree.ElementTree，不需要外部套件。
    """
    import xml.etree.ElementTree as ET
    from urllib.parse import unquote

    NS = "http://www.w3.org/2005/Atom"
    items = []
    for feed_url in GOOGLE_ALERT_FEEDS:
        r = get(feed_url)
        if not r:
            continue
        try:
            root = ET.fromstring(r.content)
        except Exception as e:
            log.warning(f"  [Google Alerts] XML 解析失敗：{e}")
            continue
        for entry in root.findall(f"{{{NS}}}entry"):
            link_el = entry.find(f"{{{NS}}}link")
            link = link_el.get("href", "") if link_el is not None else ""
            m = re.search(r"[?&]url=([^&]+)", link)
            actual_url = unquote(m.group(1)) if m else link
            title_el = entry.find(f"{{{NS}}}title")
            title = re.sub(r"<[^>]+>", "", title_el.text or "").strip() if title_el is not None else ""
            pub_el = entry.find(f"{{{NS}}}published")
            dt = (pub_el.text or "")[:10] if pub_el is not None else ""
            if title and len(title) > 5:
                items.append({"title": title, "date": dt, "url": actual_url, "agency": "Google Alerts"})

    seen, unique = set(), []
    for i in items:
        if i["url"] not in seen:
            seen.add(i["url"])
            unique.append(i)
    log.info(f"  [Google Alerts] {len(unique)} 筆")
    return unique


# ── Claude 備用解析（當精準 parser 失敗時）──────────────────────────────────

PARSE_PROMPT = """你是政府標案資料擷取助手。
以下是某政府機關「標案/招標/出租」頁面的文字。
找出所有標案或出租公告，回傳 JSON 陣列：
[{{"title":"標案名稱","date":"日期或空字串","url":"連結或空字串"}}]
只回傳 JSON，無說明文字。若無標案回傳 []。
頁面文字：\n{text}"""

def parse_with_claude_fallback(text: str, name: str, base: str) -> list[dict]:
    if not CONFIG["api_key"]: return []
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": CONFIG["api_key"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": CONFIG["claude_model"], "max_tokens": 2000,
                  "messages": [{"role": "user", "content": PARSE_PROMPT.format(text=text)}]},
            timeout=60,
        )
        resp = r.json()
        if "error" in resp:
            log.warning(f"  [{name}] Claude API 錯誤：{resp['error'].get('type')} — {resp['error'].get('message','')[:100]}")
            return []
        raw = resp["content"][0]["text"].strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        items = json.loads(raw)
        for item in items:
            u = item.get("url", "")
            if u and not u.startswith("http"):
                item["url"] = urljoin(base, u)
        return items if isinstance(items, list) else []
    except Exception as e:
        log.warning(f"  [{name}] Claude fallback 失敗：{e}")
        return []


# ── 各網站設定 ────────────────────────────────────────────────────────────────
SOURCES = [
    {
        "name": "台北自來水處",
        "url":  "https://www.water.gov.taipei/News.aspx?n=D2818696FF5048B8&sms=B6EE39DA23E072F5",
        "fn":   parse_taipei_water,
        "whitelist": [], "blacklist": [], "regions": [],
    },
    {
        "name": "國營台鐵",
        "url":  "https://www.railway.gov.tw/tra-tip-web/adr/rent-tender-1?&activePage=1",
        "fn":   parse_tra,
        "whitelist": [], "blacklist": [], "regions": [],
    },
    {
        "name": "農業部 瑠公管理處",
        "url":  "https://www.ialgo.nat.gov.tw/news/NewsPage3?a=10010",
        "fn":   parse_ialgo,
        "whitelist": [], "blacklist": [], "regions": [],
    },
    {
        "name": "郵局房地產出租",
        "url":  "https://www.post.gov.tw/post/internet/Real_estate/index.jsp?ID=904",
        "fn":   parse_post,
        "whitelist": [], "blacklist": [], "regions": ["台北", "臺北", "新北"],
    },
    {
        "name": "台北市財政局",
        "url":  "https://dof.gov.taipei/News.aspx?n=DBCAF43864F42187&sms=148C417C1585EF00",
        "fn":   parse_taipei_dof,
        "whitelist": [], "blacklist": [], "regions": [],
    },
    {
        "name": "台北市都市更新處",
        "url":  "https://uro.gov.taipei/News.aspx?n=3ADF6474408DA0C5&sms=78D644F2755ACCAA",
        "fn":   parse_taipei_uro,
        "whitelist": [], "blacklist": [], "regions": [],  # 已是台北市機關；靠 GLOBAL_FILTER whitelist 篩標租類
    },
    {
        "name": "國家住宅及都市更新中心",
        "url":  "https://www.hurc.org.tw/hurc/procurement",
        "fn":   parse_hurc,
        "whitelist": [], "blacklist": [], "regions": [],
    },
    {
        "name": "新北市住都中心",
        "url":  "https://www.nthurc.org.tw/procurement/previous/announcements",
        "fn":   parse_nthurc,
        "whitelist": [], "blacklist": [], "regions": [],  # agency 帶「新北市」
    },
    {
        "name": "臺北市住都中心",
        "url":  "https://thurc.org.taipei/ThurcTaipei/Portal/Procurement?kind=1",
        "fn":   parse_thurc,
        "whitelist": [], "blacklist": [], "regions": [],  # agency 帶「臺北市」
    },
    {
        "name": "國有財產署",
        "url":  "https://esvc.fnp.gov.tw/rtMsg?svcId=5eafac8df8c649ba9cf62a591e44223c",
        "fn":   parse_fnp,
        "whitelist": [], "blacklist": [], "regions": [],
        "skip_global_filter": True,  # 標題為組合字串，已在 parser 篩北區分署
    },
    {
        "name": "政府採購網",
        "url":  "https://web.pcc.gov.tw/prkms/tender/common/basic/readTenderBasic",
        "fn":   parse_pcc,
        "whitelist": ["出租", "標租", "租賃", "招租", "房地", "不動產", "標售", "廳舍", "地上物", "閒置空間", "公有土地"],
        "blacklist": [],
        "regions":   ["台北", "臺北", "新北"],
    },
    {
        "name": "教育部學產基金",
        "url":  "https://depart.moe.edu.tw/ed4100/News.aspx?n=D62A8AE8773C5F8A&sms=4FEEAAFFCFBA1F3D",
        "fn":   parse_moe_xuechan,
        "whitelist": ["標租", "出租", "租賃", "招租", "房地", "不動產", "標售"],
        "blacklist": [],
        "regions":   ["台北", "臺北", "新北"],  # 學產基金全國，篩雙北
    },
    {
        "name": "台北市都發局",
        "url":  "https://udd.gov.taipei/events/psxwq1j",
        "fn":   parse_taipei_udd,
        "whitelist": [], "blacklist": [], "regions": [],  # 已是台北市機關
    },
    {
        "name": "國防部政治作戰局",
        "url":  "https://gpwd.mnd.gov.tw/Publish.aspx?cnid=609",
        "fn":   parse_gpwd,
        "whitelist": ["標租", "出租", "租賃", "招租", "土地", "眷村", "不動產", "房地"],
        "blacklist": [],
        "regions":   ["台北", "臺北", "新北"],  # 眷村遍布全台，只留雙北
    },
    {
        "name": "土地銀行出租不動產",
        "url":  "https://www.landbank.com.tw/Bulletin/RentRealty",
        "fn":   parse_landbank,
        "whitelist": ["出租", "標租", "租賃", "招租", "不動產", "房地"],
        "blacklist": [],
        "regions":   ["台北", "臺北", "新北"],  # 公股銀行房產遍布全台，篩雙北
    },
    {
        "name": "Google Alerts",
        "url":  "https://www.google.com/alerts",
        "fn":   parse_google_alerts,
        "whitelist": ["標租", "出租", "租賃", "招租", "標售", "不動產", "房地", "招商"],
        "blacklist": [],
        "regions":   ["台北", "臺北", "新北", "gov.tw"],  # gov.tw 讓全台政府公告通過
    },
]


def _nfkc(item: dict) -> tuple[str, str]:
    """NFKC：政府網站偶爾用相容字（如「北」U+F963），不轉換會比對不到「臺北」。"""
    return (unicodedata.normalize("NFKC", item.get("title") or ""),
            unicodedata.normalize("NFKC", item.get("agency") or ""))


def classify_location(item: dict) -> str:
    """回傳 "in"（雙北）、"out"（外縣市）、"unknown"（看不出來）。標題比機關名稱優先。"""
    if not TAIPEI_ONLY or not GLOBAL_FILTER.get("regions"):
        return "in"   # regions 清空＝不限地區（dry_run_all_regions.py 會這樣用）
    title, agency = _nfkc(item)
    text  = title + agency
    north = re.compile(r"[台臺]北|新北")
    # 台鐵標題開頭的「【臺北營業分處】」是承辦單位不是地點（該處也管新竹、桃園、基隆），先拿掉再判斷
    place = re.sub(r"[臺台]北營業分處", "", title)
    if north.search(place):
        return "in"
    if OTHER_COUNTY_RE.search(place):
        return "out"
    # 機關本身在外縣市：「屏東縣○○鄉公所」的萬里段、「臺北榮民總醫院桃園分院」
    if OTHER_COUNTY_RE.search(agency) and not north.search(agency):
        return "out"
    if re.search(rf"(?:{OTHER_COUNTY_LOOSE_RE.pattern})\w{{0,4}}(?:分院|分校|分部)", agency):
        return "out"
    if any(k in text for k in GLOBAL_FILTER.get("regions", [])):
        return "in"
    if OTHER_COUNTY_LOOSE_RE.search(text) or any(k in text for k in OTHER_AGENCIES):
        return "out"   # 先於 TAIPEI_AGENCIES：臺大醫院新竹分院等分支機構不在雙北
    if any(k in text for k in TAIPEI_AGENCIES):
        return "in"
    return "unknown"


def _passes_keywords(item: dict) -> bool:
    """只看白名單與黑名單，不看地區。"""
    title, _  = _nfkc(item)
    whitelist = GLOBAL_FILTER.get("whitelist", [])
    social    = bool(SOCIAL_HOUSING_RE.search(title))
    if (whitelist and not any(k in title for k in whitelist)
            and not PARKING_OPERATION_RE.search(title) and not social):
        return False
    return not any(k in title for k in GLOBAL_FILTER.get("blacklist", [])
                   if not (social and k in SOCIAL_HOUSING_EXEMPT))


def passes_filters(item: dict) -> bool:
    """套用 GLOBAL_FILTER 的白名單、黑名單、地區篩選（所有來源共用）。"""
    return classify_location(item) == "in" and _passes_keywords(item)


def is_unknown_location(item: dict) -> bool:
    """關鍵字符合、但看不出在哪個縣市 → 列入 LINE「地點不明」清單，由人判斷。"""
    return classify_location(item) == "unknown" and _passes_keywords(item)


# ── state.json：本地 + GitHub 雙重儲存 ───────────────────────────────────────

GH_STATE_PATH = "state.json"   # 在 GitHub repo 裡的路徑

def load_state() -> dict:
    """先從 GitHub 載，失敗再從本地載"""
    if CONFIG["gh_token"] and CONFIG["gh_repo"]:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{CONFIG['gh_repo']}/contents/{GH_STATE_PATH}",
                headers={"Authorization": f"Bearer {CONFIG['gh_token']}", "Accept": "application/vnd.github+json"},
                timeout=15,
            )
            if r.status_code == 200:
                data = r.json()
                content = json.loads(b64decode(data["content"]).decode("utf-8"))
                content["_gh_sha"] = data["sha"]   # 儲存 sha 供後續更新用
                log.info("✅ state.json 從 GitHub 載入")
                return content
        except Exception as e:
            log.warning(f"GitHub 載入 state 失敗：{e}")

    if STATE_FILE.exists():
        try:
            log.info("📂 state.json 從本地載入")
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state: dict):
    """先存本地，再 commit 到 GitHub"""
    sha = state.pop("_gh_sha", None)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    if CONFIG["gh_token"] and CONFIG["gh_repo"]:
        try:
            today = date.today().strftime("%Y-%m-%d")
            payload = {
                "message": f"chore: update state.json {today}",
                "content": b64encode(json.dumps(state, ensure_ascii=False, indent=2).encode()).decode(),
                "branch": "main",
            }
            if sha:
                payload["sha"] = sha
            r = requests.put(
                f"https://api.github.com/repos/{CONFIG['gh_repo']}/contents/{GH_STATE_PATH}",
                headers={"Authorization": f"Bearer {CONFIG['gh_token']}", "Accept": "application/vnd.github+json"},
                json=payload,
                timeout=15,
            )
            if r.status_code in (200, 201):
                log.info("✅ state.json 已 commit 到 GitHub")
            else:
                log.warning(f"GitHub commit 失敗：{r.status_code} {r.text[:200]}")
        except Exception as e:
            log.warning(f"GitHub commit 異常：{e}")


SENT_LOG_FILE      = SCRIPT_DIR / "sent_log.json"
SENT_LOG_KEEP_DAYS = 30
GH_SENT_LOG_PATH   = "sent_log.json"


def save_sent_log(results: dict, run_time: str, line_pushed: bool):
    """將本次執行完整資訊存入 sent_log.json，保留最近 N 天，並 commit 到 GitHub。"""
    key = f"{date.today()} {run_time}"
    total_fetched = sum(len(d.get("all", []))    for d in results.values())
    total_new     = sum(len(d.get("new", []))    for d in results.values())
    total_notify  = sum(len(d.get("notify", [])) for d in results.values())

    all_zero = total_fetched == 0
    entry = {
        "_summary": {
            "total_fetched": total_fetched,
            "total_new":     total_new,
            "total_notify":  total_notify,
            "line_pushed":   line_pushed,
            **({"note": "⚠️ 所有來源 fetched=0，疑似網路失敗或全部被 IP 封鎖"} if all_zero else {}),
        }
    }
    for name, d in results.items():
        entry[name] = {
            "fetched": len(d.get("all", [])),
            "new":     len(d.get("new", [])),
            "notify":  len(d.get("notify", [])),
            **({"error": d["error"]} if d.get("error") else {}),
            **({"items": [i.get("title", "") for i in d["notify"]]} if d.get("notify") else {}),
            **({"unknown": [f"{i.get('agency', '')}｜{i.get('title', '')}" for i in d["unknown"]]} if d.get("unknown") else {}),
        }

    # 從 GitHub 讀取現有記錄（取得 sha 供更新用）
    log_data: dict = {}
    gh_sha: str | None = None
    if CONFIG["gh_token"] and CONFIG["gh_repo"]:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{CONFIG['gh_repo']}/contents/{GH_SENT_LOG_PATH}",
                headers={"Authorization": f"Bearer {CONFIG['gh_token']}", "Accept": "application/vnd.github+json"},
                timeout=15,
            )
            if r.status_code == 200:
                data = r.json()
                gh_sha   = data["sha"]
                log_data = json.loads(b64decode(data["content"]).decode("utf-8"))
        except Exception as e:
            log.warning(f"GitHub 讀取 sent_log 失敗：{e}")

    # 若 GitHub 讀取失敗，退回本地
    if not log_data and SENT_LOG_FILE.exists():
        try:
            log_data = json.loads(SENT_LOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass

    log_data[key] = entry

    # 只保留最近 SENT_LOG_KEEP_DAYS 天
    cutoff = (date.today() - timedelta(days=SENT_LOG_KEEP_DAYS)).strftime("%Y-%m-%d")
    log_data = {k: v for k, v in log_data.items() if k[:10] >= cutoff}

    # 寫本地備份
    SENT_LOG_FILE.write_text(json.dumps(log_data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(f"✅ sent_log.json 已更新（key: {key}）")

    # commit 到 GitHub
    if CONFIG["gh_token"] and CONFIG["gh_repo"]:
        try:
            today_str = date.today().strftime("%Y-%m-%d")
            payload = {
                "message": f"chore: update sent_log.json {today_str}",
                "content": b64encode(json.dumps(log_data, ensure_ascii=False, indent=2).encode()).decode(),
                "branch":  "main",
            }
            if gh_sha:
                payload["sha"] = gh_sha
            r = requests.put(
                f"https://api.github.com/repos/{CONFIG['gh_repo']}/contents/{GH_SENT_LOG_PATH}",
                headers={"Authorization": f"Bearer {CONFIG['gh_token']}", "Accept": "application/vnd.github+json"},
                json=payload,
                timeout=15,
            )
            if r.status_code in (200, 201):
                log.info("✅ sent_log.json 已 commit 到 GitHub")
            else:
                log.warning(f"GitHub commit sent_log 失敗：{r.status_code} {r.text[:200]}")
        except Exception as e:
            log.warning(f"GitHub commit sent_log 異常：{e}")


def normalize_date(text: str) -> str:
    """把西元／民國、各種分隔符的日期統一成 YYYY-MM-DD；解析不出來回傳空字串。"""
    if not text:
        return ""
    found = _extract_dates(str(text))
    return found[0].isoformat() if found else ""


def _norm_title(title: str) -> str:
    """去重用標題：NFKC 全半形統一、轉小寫、去掉空白與標點，只留文字與數字。"""
    t = unicodedata.normalize("NFKC", title or "").casefold()
    return re.sub(r"[\W_]+", "", t)


def _item_fields(entry) -> tuple[str, str, str, str]:
    """回傳 (id, 正規化標題, 正規化日期, url)；舊 state 裡的純字串記錄視為只有標題。"""
    d = entry if isinstance(entry, dict) else {"title": entry}
    return (
        (d.get("id") or "").strip(),
        _norm_title(d.get("title", "")),
        normalize_date(d.get("date", "")),
        d.get("url") or "",
    )


def find_new_items(name: str, items: list[dict], state: dict) -> list[dict]:
    """去重規則（url 不參與比對，網址改版或帶動態參數都不會被當新案）：
      1. 有 id（案號）→ 以 id 比對
      2. 否則以「正規化標題」比對
         - 同標題，且新舊任一邊沒有日期 → 視為同一案（日期空白不再造成重推）
         - 同標題，兩邊都有日期且不同 → 視為重新公告（流標後再招標），算新案
    state 裡的記錄不存 key，每次由 title/id/date 即時計算，因此不需要遷移。
    """
    existing = list(state.get(name, []))
    by_id: dict[str, int] = {}
    by_title: dict[str, list[int]] = {}
    for idx, e in enumerate(existing):
        eid, et, _, _ = _item_fields(e)
        if eid:
            by_id[eid] = idx
        if et:
            by_title.setdefault(et, []).append(idx)

    def find_match(i: dict):
        iid, it, idate, _ = _item_fields(i)
        if iid and iid in by_id:
            return by_id[iid]
        if not it:
            return None
        for idx in by_title.get(it, []):
            _, _, edate, _ = _item_fields(existing[idx])
            if not idate or not edate or idate == edate:
                return idx
        return None

    new: list[dict] = []
    for i in items:
        idx = find_match(i)
        iid, it, idate, _ = _item_fields(i)
        rec = {"id": i.get("id", ""), "title": i.get("title", ""),
               "date": idate or i.get("date", ""), "url": i.get("url", ""),
               "agency": i.get("agency", "")}
        if idx is None:
            new.append(i)
            existing.append(rec)
            idx = len(existing) - 1
            if iid:
                by_id[iid] = idx
            if it:
                by_title.setdefault(it, []).append(idx)
        else:
            # 已見過：只補齊舊記錄缺的欄位（url／date／id），並刷新 url，不算新案
            old = existing[idx] if isinstance(existing[idx], dict) else {"title": existing[idx], "id": "", "date": "", "url": ""}
            for k in ("id", "date", "agency"):
                if not old.get(k) and rec.get(k):
                    old[k] = rec[k]
            if rec["url"]:
                old["url"] = rec["url"]
            existing[idx] = old
    state[name] = existing[-300:]
    return new


BACKFILL_ONCE        = "2026-12-31"   # 改全台後的一次性補推；做過會記在 state["_backfill"]，之後不再放寬
BACKFILL_ONCE_WINDOW = 15             # 一次性補推放寬到近 15 天，之後補推一律用 DATE_WINDOW_DAYS


def load_sent_titles() -> set[str]:
    """sent_log.json（近 30 天）推播過的標題。舊的 state 記錄沒有 pushed 欄位，靠這份判斷推過沒。"""
    try:
        data = json.loads(SENT_LOG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"讀不到 sent_log.json，這次不補推：{e}")
        return set()
    return {_norm_title(t) for run in data.values() for n, d in run.items() if n != "_summary"
            for t in d.get("items", [])}


def find_missed_items(name: str, state: dict, new_items: list[dict], sent: set[str],
                      skip_filters: bool, window: int) -> list[dict]:
    """看過但沒推過、現在符合篩選條件的案件（例如放寬地區前被擋掉的）。
    沒有日期的不補，否則會把多年前的舊案翻出來；Google Alerts 只補政府與學校網站，不補新聞。"""
    fresh  = {_norm_title(i.get("title", "")) for i in new_items}
    missed = []
    for e in state.get(name, []):
        if not isinstance(e, dict) or e.get("pushed") or not normalize_date(e.get("date", "")):
            continue
        key = _norm_title(e.get("title", ""))
        if not key or key in sent or key in fresh:
            continue
        if name == "Google Alerts" and not re.search(r"https?://[^/]+\.(?:gov|edu)\.tw(?:/|$)", e.get("url") or ""):
            continue
        if (skip_filters or passes_filters(e)) and is_within_date_window(e, window):
            fresh.add(key)
            missed.append(dict(e))
    return missed


def mark_pushed(name: str, state: dict, notify: list[dict]):
    keys = {_norm_title(i.get("title", "")) for i in notify}
    for e in state.get(name, []):
        if isinstance(e, dict) and _norm_title(e.get("title", "")) in keys:
            e["pushed"] = True


def _extract_dates(text: str) -> list[date]:
    """從字串擷取完整日期（年月日），支援民國／西元、多種分隔符。"""
    found = []
    # 西元：2026-05-12、2026/05/12、2026年05月12日
    for m in re.finditer(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text):
        try:
            found.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    # 民國：115-05-12、115/05/12、115.05.12、115年05月12日
    for m in re.finditer(r"\b(1\d{2})[/\-.年](\d{1,2})[/\-.月](\d{1,2})", text):
        try:
            found.append(date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    return found


def is_within_date_window(item: dict, window_days: int = DATE_WINDOW_DAYS) -> bool:
    """若標案公告日期在今日 ±window_days 天內則回傳 True；無法解析日期則放行。
    優先用 date 欄位，為空時才掃 title 作為備援。
    """
    today = date.today()
    lo = today - timedelta(days=window_days)
    hi = today + timedelta(days=window_days)

    date_str = item.get("date", "").strip()
    candidates = _extract_dates(date_str) if date_str else _extract_dates(item.get("title", ""))
    if not candidates:
        return True  # 無法解析 → 放行
    return any(lo <= d <= hi for d in candidates)


# ── LINE 推播 ─────────────────────────────────────────────────────────────────

def _push(messages: list[dict]):
    if DRY_RUN:
        log.info(f"[DRY RUN] 略過 LINE 推播（{len(messages)} 則）")
        return
    if not CONFIG["line_token"]:
        log.warning("未設定 LINE_CHANNEL_TOKEN")
        return
    r = requests.post(
        "https://api.line.me/v2/bot/message/broadcast",
        headers={"Authorization": f"Bearer {CONFIG['line_token']}", "Content-Type": "application/json"},
        json={"messages": messages},
        timeout=30,
    )
    if r.status_code == 200:
        log.info(f"✅ LINE broadcast 成功（{len(messages)} 則）")
    else:
        log.warning(f"LINE broadcast 失敗：{r.status_code} {r.text[:300]}")


def push_in_batches(messages: list[dict]):
    for i in range(0, len(messages), 5):
        _push(messages[i:i+5])


def _watch_key(title: str) -> str:
    """同一則公告在不同來源的去重 key：去掉 Google Alerts 標題尾巴的「 - 網站名」再正規化。"""
    return _norm_title(re.sub(r"\s+-\s+[^-]+$", "", title or ""))


def collect_watch(results: dict, state: dict) -> dict:
    """掃「今天所有來源抓到的項目」＋「state.json 歷史」，整理 WATCHLIST 各案的公告。

    回傳 {案名: {"records": [...], "hints": [...]}}
      record = {title, date, url, source, new, reposts}，依日期（無日期用首次追蹤日）新→舊
      new    = 這則公告第一次被追蹤到；某案第一次追蹤時只有日期窗內（近 10 天）的才標 new，避免把歷史當新進度
      reposts= 同一則公告的 Google Alerts 轉載數（轉載本身不另列）
      hints  = hint_keywords 命中、今天抓到、日期窗內、第一次出現的項目
    會更新 state["_watch"]（記錄已追蹤過的公告 key 與首次追蹤日；dry-run 不存檔）。
    """
    today   = date.today().isoformat()
    src_url = {s["name"]: s["url"] for s in SOURCES}
    today_pool = [(n, i) for n, d in results.items() for i in d.get("all", [])]
    pool = list(today_pool)
    for name, entries in state.items():
        if name.startswith("_") or not isinstance(entries, list):
            continue
        pool += [(name, e if isinstance(e, dict) else {"title": e}) for e in entries]

    watch_state = state.setdefault("_watch", {})
    report: dict[str, dict] = {}
    for case in WATCHLIST:
        first  = case["name"] not in watch_state      # 第一次追蹤這案：歷史公告不標 🆕
        cs     = watch_state.setdefault(case["name"], {"since": date.today().isoformat(), "seen": {}, "hints": []})
        kws    = [_norm_title(k) for k in case["keywords"]]
        recs: dict[str, dict] = {}
        for name, it in pool:
            title = it.get("title", "")
            if not any(k and k in _norm_title(title) for k in kws):
                continue
            key = _watch_key(title)
            url = it.get("url") or ""
            rec = recs.get(key)
            if rec is None:
                recs[key] = {"title": title, "date": normalize_date(it.get("date", "")),
                             "url": url if url.startswith("http") else src_url.get(name, ""),
                             "source": name, "reposts": 0}
            elif url.startswith("http") and (not rec["url"] or rec["url"] == src_url.get(rec["source"])):
                rec["url"], rec["source"] = url, name   # 優先保留個別公告頁網址
        # Google Alerts 轉載（例如「檢送本部「…」」）併到一手公告底下，只計數
        firsthand = {k: r for k, r in recs.items() if r["source"] != "Google Alerts"}
        for k in [k for k, r in recs.items() if r["source"] == "Google Alerts"]:
            parent = next((fk for fk in firsthand if fk[:20] and fk[:20] in k), None)
            if parent:
                firsthand[parent]["reposts"] += 1
                cs["seen"].setdefault(k, today)
                del recs[k]
        for key, rec in recs.items():
            # 第一次追蹤這案時，只有「公告日期在日期窗內」的才算新進度（例如 2 天前剛出的新一輪招租），
            # 更早的歷史公告（第 1、2 次標租等）不標 🆕
            recent = bool(rec["date"]) and is_within_date_window({"date": rec["date"]})
            rec["new"] = key not in cs["seen"] and (not first or recent)
            cs["seen"].setdefault(key, today)
            rec["first_seen"] = cs["seen"][key]
        # 提示：只看今天抓到、日期窗內、沒提示過的
        hints = []
        hkws  = [_norm_title(k) for k in case.get("hint_keywords", [])]
        for name, it in today_pool:
            title = it.get("title", "")
            key   = _watch_key(title)
            if (hkws and any(k in _norm_title(title) for k in hkws) and key not in recs
                    and key not in cs["hints"] and is_within_date_window(it)):
                url = it.get("url") or ""
                hints.append({"title": title, "date": normalize_date(it.get("date", "")),
                              "url": url if url.startswith("http") else src_url.get(name, ""), "source": name})
                cs["hints"].append(key)
        report[case["name"]] = {
            "records": sorted(recs.values(), key=lambda r: r["date"] or r["first_seen"], reverse=True),
            "hints":   hints,
        }
    return report


def _md(iso: str) -> str:
    return f"{iso[5:7]}/{iso[8:10]}" if len(iso) == 10 else (iso or "日期不明")


def _watch_summary_lines(watch: dict) -> list[str]:
    """文字摘要裡的「📌 追蹤案件」段落。"""
    lines = ["\n📌 追蹤案件"]
    for case in WATCHLIST:
        w     = watch.get(case["name"], {"records": [], "hints": []})
        recs  = w["records"]
        new   = [r for r in recs if r["new"]]
        if new:
            lines.append(f"🆕 {case['short']}：新公告 {len(new)} 則")
            for r in new[:3]:
                lines.append(f"  ▸ {r['title'][:40]}（{_md(r['date'] or r['first_seen'])}）")
        elif recs:
            r = recs[0]
            t = r["title"] if len(r["title"]) <= 32 else r["title"][:32] + "…"
            lines.append(f"・{case['short']}：無新動態（上次更新 - {_md(r['date'] or r['first_seen'])} {t}）")
        else:
            lines.append(f"・{case['short']}：尚未在任何來源找到公告")
        for h in w["hints"][:2]:
            lines.append(f"  ⚠️ 批次公告可能含本案，請點開清冊確認：{h['title'][:30]}（{_md(h['date'])}）")
    return lines


def _watch_bubbles(watch: dict) -> list[dict]:
    """有新公告（或新提示）的追蹤案件各一張橘色 Flex 卡片，可點開原始公告。"""
    bubbles = []
    for case in WATCHLIST:
        w    = watch.get(case["name"], {"records": [], "hints": []})
        rows = [(r, "🆕 ") for r in w["records"] if r["new"]] + [(h, "⚠️ ") for h in w["hints"]]
        if not rows:
            continue
        body = []
        for r, icon in rows[:8]:
            meta = f"📅 {r['date'] or r.get('first_seen', '') or '日期不明'}｜{r['source']}"
            if r.get("reposts"):
                meta += f"｜+{r['reposts']} 轉載"
            row = {"type": "box", "layout": "vertical", "margin": "md", "contents": [
                {"type": "text", "text": f"{icon}{r['title'][:60]}", "size": "sm", "color": "#1d4ed8", "wrap": True},
                {"type": "text", "text": meta, "size": "xs", "color": "#9ca3af", "margin": "xs", "wrap": True},
            ]}
            if r["url"].startswith("http"):
                row["action"] = {"type": "uri", "uri": r["url"]}
            body.append(row)
        n_new = sum(1 for _, i in rows if i == "🆕 ")
        sub   = f"🆕 今日新進度 {n_new} 則" if n_new else "⚠️ 批次公告可能含本案"
        bubble = {
            "type": "flex",
            "altText": f"📌 {case['short']}：{sub}",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box", "layout": "vertical", "backgroundColor": "#b45309", "paddingAll": "16px",
                    "contents": [
                        {"type": "text", "text": f"📌 {case['name']}", "color": "#ffffff", "weight": "bold", "size": "md", "wrap": True},
                        {"type": "text", "text": sub, "color": "#fde68a", "size": "sm", "margin": "xs"},
                    ],
                },
                "body": {"type": "box", "layout": "vertical", "paddingAll": "16px", "contents": body},
            },
        }
        first_url = next((r["url"] for r, _ in rows if r["url"].startswith("http")), "")
        if first_url:
            bubble["contents"]["footer"] = {
                "type": "box", "layout": "vertical", "backgroundColor": "#f9fafb", "paddingAll": "10px",
                "contents": [{"type": "button", "style": "link", "color": "#b45309", "height": "sm",
                              "action": {"type": "uri", "label": "前往原始網頁", "uri": first_url}}],
            }
        bubbles.append(bubble)
    return bubbles


def _unknown_messages(results: dict) -> list[dict]:
    """「❓ 地點不明」文字訊息：不發卡片、不進 ERP。每則最多 10 筆（LINE 單則上限 5000 字）。"""
    items  = [i for d in results.values() for i in d.get("unknown", [])]
    chunks = [items[i:i + 10] for i in range(0, len(items), 10)]
    out = []
    for n, chunk in enumerate(chunks, 1):
        page  = f"（{n}/{len(chunks)}）" if len(chunks) > 1 else ""
        lines = [f"❓ 地點不明，請確認是否在雙北：共 {len(items)} 筆{page}"]
        for i in chunk:
            url = (i.get("url") or "").split("&searchAssetsName=")[0]   # 去掉查詢條件，縮短網址
            lines.append(f"\n▸ {i.get('agency') or '機關不明'}｜{i.get('title', '')[:80]}\n{url}")
        out.append({"type": "text", "text": "\n".join(lines)})
    return out


# LINE 單張卡片上限 30 KB、網址 1000 字。抓 24 KB／30 筆留餘裕，超過就接到下一則訊息
MAX_CARD_BYTES = 24 * 1024
MAX_CARD_ITEMS = 30


def _source_heading(src: dict, total: int, cont: bool) -> dict:
    """來源標題列，點了開該機關的列表頁。"""
    return {"type": "box", "layout": "vertical", "backgroundColor": "#1d4ed8", "paddingAll": "10px",
            "cornerRadius": "6px", "margin": "xl", "action": {"type": "uri", "uri": src["url"]},
            "contents": [{"type": "text", "text": f"{src['name']}　{total} 筆{'（續）' if cont else ''}",
                          "color": "#ffffff", "weight": "bold", "size": "md", "wrap": True}]}


def _case_row(src: dict, item: dict) -> dict:
    """一筆案件一段文字「月/日 案名」，點了開公告。"""
    url = item.get("url") or ""
    if not url.startswith("http") or len(url) > 1000:
        url = src["url"]
    iso   = normalize_date(item.get("date", ""))
    spans = [{"type": "span", "text": f"{_md(iso)}  ", "color": "#9ca3af", "size": "xs"}] if iso else []
    spans.append({"type": "span", "text": (item.get("title") or "（無標題）")[:60], "color": "#1d4ed8"})
    return {"type": "text", "size": "sm", "wrap": True, "margin": "lg",
            "contents": spans, "action": {"type": "uri", "uri": url}}


def _list_messages(results: dict, today: str) -> list[dict]:
    """直式清單：各來源依序往下排，每張卡片都不超過大小與筆數上限。"""
    size  = lambda o: len(json.dumps(o).encode()) + 2   # requests 送出時中文會跳脫，用同樣方式計算
    cards: list[list[dict]] = []
    used = count = 0
    for src in SOURCES:
        items = results.get(src["name"], {}).get("notify", [])
        for n, item in enumerate(items):
            row  = _case_row(src, item)
            head = _source_heading(src, len(items), n > 0)
            need = size(row) + (size(head) if n == 0 else 0)
            if not cards or count >= MAX_CARD_ITEMS or used + need > MAX_CARD_BYTES:
                cards.append([head])
                used, count = 300 + size(head), 0
            elif n == 0:
                cards[-1].append(head)
                used += size(head)
            cards[-1].append(row)
            used  += size(row)
            count += 1
    total = sum(len(d.get("notify", [])) for d in results.values())
    out = []
    for i, rows in enumerate(cards, 1):
        rows[0] = {**rows[0], "margin": "none"}
        page = f"（{i}/{len(cards)}）" if len(cards) > 1 else ""
        out.append({"type": "flex", "altText": f"🆕 政府標案 {today}：{total} 筆{page}",
                    "contents": {"type": "bubble", "size": "mega",
                                 "body": {"type": "box", "layout": "vertical", "paddingAll": "12px", "contents": rows}}})
    return out


def build_line_messages(results: dict, run_time: str, original_date: str = "",
                        watch: dict | None = None) -> list[dict]:
    today        = original_date or date.today().strftime("%Y/%m/%d")
    total_notify = sum(len(v.get("notify", [])) for v in results.values())
    messages     = []

    # 摘要文字（只列有新增或錯誤的來源）
    lines = [f"📋 政府標案通知 {today}", f"共新增 {total_notify} 筆\n"]
    for src in SOURCES:
        name       = src["name"]
        d          = results.get(name, {})
        notify     = d.get("notify", [])
        err        = d.get("error")
        if err:
            lines.append(f"⚠️ {name}：抓取失敗")
        elif notify:
            lines.append(f"\n🆕 {name}：{len(notify)} 筆")
            for item in notify[:5]:
                lines.append(f"  ▸ {item.get('title', '')[:40]}")
            if len(notify) > 5:
                lines.append(f"  …另 {len(notify) - 5} 筆，見下方卡片")
    if watch:
        lines += _watch_summary_lines(watch)
    lines.append("\n⚠️ 免責聲明：本通知由自動爬蟲產生，資料僅供參考，請以各機關官方公告為準。")
    messages.append({"type": "text", "text": "\n".join(lines)})
    messages += _unknown_messages(results)

    # 所有來源由上往下排在同一張直式卡片，太長就接到下一則
    messages += _list_messages(results, today)

    if watch:
        messages += _watch_bubbles(watch)

    return messages


# ── 主程式 ────────────────────────────────────────────────────────────────────
# ── 送一份到安幸 ERP（標案追蹤器）────────────────────────────────────────────

def push_to_anxing(results: dict):
    """把今天要推播的標案送一份到安幸 ERP。只送 notify，跟 LINE 一模一樣。

    ★ 失敗不 raise —— LINE 推播是主要功能，不能被這個拖累。
    """
    url = os.getenv("ANXING_URL", "").strip()
    key = os.getenv("ANXING_KEY", "").strip()   # secret 常帶結尾換行，會讓 header 被 requests 拒絕
    if not url or not key:
        log.info("  ↷ 沒設 ANXING_URL / ANXING_KEY，跳過 ERP 匯入")
        return

    records = []
    for name, d in results.items():
        for it in d.get("notify", []):
            records.append({
                "source": name,
                "title":  it.get("title", ""),
                "url":    it.get("url") or "",
                "agency": it.get("agency") or "",
                "date":   normalize_date(it.get("date") or ""),   # 公告日期（YYYY-MM-DD），不是截標日期
            })

    if not records:
        log.info("  ↷ 今天沒有要推播的，不打 ERP")
        return

    try:
        r = requests.post(url, json={"records": records},
                          headers={"x-import-key": key}, timeout=30)
        if r.status_code == 200:
            log.info(f"  ✅ ERP 匯入：{r.text[:200]}")
        else:
            log.warning(f"  ⚠ ERP 匯入失敗 {r.status_code}：{r.text[:200]}")
    except Exception as e:
        log.warning(f"  ⚠ ERP 匯入異常（不影響 LINE 推播）：{e}")
      
def main():
    run_time = datetime.now().strftime("%H:%M")
    log.info(f"=== 開始執行 {date.today()} {run_time} ===")

    state   = load_state()
    results = {}

    # 一次性清除舊版本遺留的垃圾 state key（v11：永久移除新北市政府不動產標租，雜訊來源）
    _STATE_VER = 11
    if state.get("_version", 0) < _STATE_VER:
        for _src in ["新北市政府不動產標租", "新北市政府財政局",
                     "土地銀行出租不動產", "台北市都發局", "郵局房地產出租"]:
            if _src in state:
                del state[_src]
                log.info(f"♻️  清除舊 state key：{_src}")
        state["_version"] = _STATE_VER

    sent = load_sent_titles()
    once = state.get("_backfill") != BACKFILL_ONCE

    for src in SOURCES:
        name = src["name"]
        log.info(f"抓取：{name}")
        try:
            items        = src["fn"]()
            new_items    = find_new_items(name, items, state)
            skip_filters = src.get("skip_global_filter", False)
            window       = DATE_WINDOW_DAYS
            if name == "政府採購網":   # 補抓時日期窗跟著放寬，否則中斷期間的案子會被日期窗擋掉
                window = max(window, int(os.getenv("PCC_BACKFILL_DAYS", "0") or 0))
            notify_items = [
                i for i in new_items
                if (skip_filters or passes_filters(i)) and is_within_date_window(i, window)
            ]
            # 補推：看過但沒推過的。sent 讀不到時不補，避免重推
            missed = find_missed_items(name, state, new_items, sent, skip_filters,
                                       max(window, BACKFILL_ONCE_WINDOW) if once else window) if sent else []
            for i in missed:
                log.info(f"  ↻ 補推 {i['date']} {i['title'][:70]}")
            notify_items += missed
            mark_pushed(name, state, notify_items)
            sent |= {_norm_title(i.get("title", "")) for i in missed}   # 同名案件不在其他來源重複補推
            unknown_items = [
                i for i in new_items
                if name in UNKNOWN_LOCATION_SOURCES and is_unknown_location(i) and is_within_date_window(i, window)
            ]
            results[name] = {"all": items, "new": new_items, "notify": notify_items,
                             "unknown": unknown_items, "error": None}
            log.info(f"  → 共 {len(items)} 筆，新增 {len(new_items)} 筆，推播 {len(notify_items)} 筆"
                     + (f"，地點不明 {len(unknown_items)} 筆" if unknown_items else ""))
        except Exception as e:
            log.error(f"  → 例外：{e}")
            results[name] = {"all": [], "new": [], "notify": [], "error": str(e)}

    if sent:
        state["_backfill"] = BACKFILL_ONCE

    # 追蹤案件：要在 save_state 之前跑，state["_watch"] 才會一起存檔
    watch = collect_watch(results, state) if WATCHLIST else None
    for case_name, w in (watch or {}).items():
        recs = w["records"]
        log.info(f"📌 追蹤 {case_name}：已知 {len(recs)} 則，今日新進度 {sum(r['new'] for r in recs)} 則，提示 {len(w['hints'])} 則")
        for r in recs[:5]:
            log.info(f"     {'🆕' if r['new'] else '  '} {r['date'] or '(無日期)':10s} [{r['source']}] {r['title'][:50]}"
                     + (f"（+{r['reposts']} 轉載）" if r["reposts"] else ""))
        for h in w["hints"]:
            log.info(f"     ⚠️ {h['date'] or '(無日期)':10s} [{h['source']}] {h['title'][:50]}")

    if DRY_RUN:
        log.info("[DRY RUN] 略過 save_state（不寫入 state.json）")
    else:
        save_state(state)
        push_to_anxing(results)

    # 摘要
    total_new    = sum(len(v["new"])    for v in results.values())
    total_notify = sum(len(v["notify"]) for v in results.values())
    print(f"\n{'='*60}")
    print(f"  每日標案摘要  {date.today()}  {run_time}")
    print(f"{'='*60}")
    for src in SOURCES:
        name   = src["name"]
        d      = results[name]
        new    = len(d["new"])
        notify = len(d["notify"])
        err    = d["error"]
        if err:
            status = f"⚠️ {err}"
        elif new:
            status = f"🆕 新增 {new} 筆（推播 {notify} 筆）"
        else:
            status = "✅ 無新增"
        print(f"  {name:22s}  共{len(d['all']):3d}筆  {status}")
        if name == "政府採購網":
            for w in PCC_WARNINGS:
                print(f"       ⚠️ {w}")
        for item in d["notify"][:3]:
            print(f"       ▸ {item.get('title','')[:55]}")
        for item in d.get("unknown", []):
            print(f"       ❓ 地點不明：{item.get('agency','')}｜{item.get('title','')[:55]}")
    print(f"{'='*60}")
    print(f"  合計新增：{total_new} 筆  推播：{total_notify} 筆")
    print(f"{'='*60}\n")

    # LINE 推播（有新案才發）
    line_pushed = False
    if total_notify > 0 or watch or any(v.get("unknown") for v in results.values()):
        # 有追蹤案件時每天都推：沒新標案那天只會有文字摘要（📌 追蹤案件段落）＋有新進度的橘卡
        messages = build_line_messages(results, run_time, watch=watch)
        if messages:
            push_in_batches(messages)
            line_pushed = total_notify > 0   # sent_log 的 line_pushed 仍只代表「有推新標案」
    else:
        log.info("無新增案件，略過 LINE 推播")

    # 儲存本次執行完整記錄到 sent_log.json（dry-run 不寫）
    if DRY_RUN:
        log.info("[DRY RUN] 略過 sent_log.json 更新")
    else:
        save_sent_log(results, run_time, line_pushed)

    log.info("=== 完成 ===")


if __name__ == "__main__":
    main()

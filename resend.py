#!/usr/bin/env python3
"""
重播指定日期的 LINE 推播內容。

用法：
  python resend.py                          # 重播今天最新一筆記錄
  python resend.py 2026-06-03               # 重播指定日期最新一筆記錄
  python resend.py "2026-12-16 11:55"       # 重播指定那一次執行
  python resend.py "2026-12-16 11:55" --skip 10
        # 每個來源跳過前 10 筆，只補發後面的（舊版 LINE 卡片只顯示前 10 筆時用）
  python resend.py list                     # 列出所有可重播的記錄

sent_log 只存標題；網址和日期會從 state.json 用標題找回來，找不到就連到來源首頁。
"""

import json
import sys
from pathlib import Path
from datetime import date

SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

from scraper import SENT_LOG_FILE, STATE_FILE, SOURCES, build_line_messages, push_in_batches, load_state
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger(__name__)


def load_log() -> dict:
    if not SENT_LOG_FILE.exists():
        log.error("找不到 sent_log.json，請先執行 scraper.py 至少一次。")
        sys.exit(1)
    return json.loads(SENT_LOG_FILE.read_text(encoding="utf-8"))


def main():
    log_data = load_log()

    arg = sys.argv[1] if len(sys.argv) > 1 else ""

    if arg == "list":
        print("\n可重播的記錄：")
        for key, entry in sorted(log_data.items(), reverse=True):
            total = entry.get("_summary", {}).get("total_notify", 0)
            print(f"  {key}  （推播 {total} 筆）")
        return

    # 找符合日期的最新記錄
    target_date = arg if arg else date.today().strftime("%Y-%m-%d")
    candidates = sorted(
        [k for k in log_data if k.startswith(target_date)],
        reverse=True
    )
    if not candidates:
        log.error(f"找不到 '{target_date}' 的記錄。")
        log.info("可用 'python resend.py list' 查看所有記錄。")
        sys.exit(1)

    key = candidates[0]
    log.info(f"重播記錄：{key}")

    # 從 key "2026-06-02 07:06" 取出原始日期 → "2026/06/02"
    original_date = key[:10].replace("-", "/")
    run_time = key[11:] if len(key) > 10 else ""

    skip = 0
    if "--skip" in sys.argv:
        skip = int(sys.argv[sys.argv.index("--skip") + 1])

    entry = log_data[key]
    state = load_state()
    results = {}
    for name, v in entry.items():
        if name == "_summary" or not isinstance(v, dict):
            continue
        titles = v.get("items", [])[skip:] if v.get("notify") else []
        by_title = {r.get("title"): r for r in state.get(name, []) if isinstance(r, dict)}
        items = []
        for t in titles:
            r = by_title.get(t, {})
            items.append({"title": t, "date": r.get("date", ""), "url": r.get("url", "")})
        results[name] = {"all": items, "new": items, "notify": items, "error": None}
    log.info("補發：" + "、".join(f"{n} {len(r['notify'])} 筆" for n, r in results.items() if r["notify"]))

    messages = build_line_messages(results, run_time, original_date=f"{original_date}（重新推播）")
    if messages:
        push_in_batches(messages)
        log.info("完成")
    else:
        log.info("該記錄無推播內容")


if __name__ == "__main__":
    main()

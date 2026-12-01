"""Standalone script to re-analyze narrow Vietnamese niches using Gemini API.

Usage on VPS:
  cd /root/creator-discovery
  ./venv/bin/python scripts/retag_niches_gemini.py
"""

import json
import os
import time
import urllib.request
import urllib.error
from pathlib import Path

from dotenv import load_dotenv
import psycopg2

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
BATCH_SIZE = 50


def call_gemini_niche(username: str, category: str, content_summary: str) -> str | None:
    prompt = (
        "Bạn là chuyên gia phân loại Influencer/KOC tại Việt Nam.\n"
        f"Creator: @{username}\n"
        f"Ngành lớn (category): {category or 'Chưa rõ'}\n"
        f"Tóm tắt nội dung / bài đăng: {(content_summary or '')[:1200]}\n\n"
        "Hãy phân tích và trả về 1 đến 3 ngách hẹp (niche) cụ thể bằng tiếng Việt, "
        "cách nhau bởi dấu phẩy (ví dụ: 'Skincare, Trị mụn', 'Thời trang nữ, Phối đồ công sở', "
        "'Review đồ công nghệ, Phụ kiện điện thoại', 'Ẩm thực đường phố, Ăn vặt').\n"
        "KHÔNG dùng tên ngành lớn chung chung như 'Sức khỏe và Làm đẹp', 'Trang phục', 'Gia dụng', 'Điện tử', 'Thực phẩm'.\n"
        "Chỉ trả về đúng chuỗi niche, không giải thích thêm."
    )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 60},
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            return text.strip(" \"'\n\r.") or None
    except urllib.error.HTTPError as e:
        if e.code == 429:
            print("  [429] Rate limited, sleeping 10s...")
            time.sleep(10)
        else:
            print(f"  [HTTP {e.code}] {e.reason}")
        return None
    except Exception as e:
        print(f"  [ERR] {e}")
        return None


def main() -> None:
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = False
    cur = conn.cursor()

    offset = 0
    updated_total = 0

    while True:
        cur.execute(
            """
            SELECT m.id, c.username, m.category, m.niche, m.content_summary
            FROM public_creator_metric m
            JOIN creator c ON c.id = m.creator_id
            WHERE m.content_summary IS NOT NULL AND length(trim(m.content_summary)) > 10
            ORDER BY m.id
            LIMIT %s OFFSET %s
            """,
            (BATCH_SIZE, offset),
        )
        rows = cur.fetchall()
        if not rows:
            print(f"=== DONE ALL! Total updated: {updated_total} ===")
            break

        print(f"=== Batch offset={offset} ({len(rows)} rows) ===")
        for metric_id, username, category, old_niche, summary in rows:
            new_niche = call_gemini_niche(username, category, summary)
            if new_niche and new_niche != old_niche:
                cur.execute(
                    "UPDATE public_creator_metric SET niche = %s WHERE id = %s",
                    (new_niche, metric_id),
                )
                conn.commit()
                updated_total += 1
                print(f"  @{username}: [{old_niche}] -> [{new_niche}]")
            time.sleep(0.4)

        offset += BATCH_SIZE

    cur.close()
    conn.close()


if __name__ == "__main__":
    main()

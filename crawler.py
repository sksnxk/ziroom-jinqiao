#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
上海地铁9号线（金桥站周边12站）自如房源实时爬虫
数据源：自如移动端列表接口 https://m.ziroom.com/wap/room/list.json
价格解码：像素精确匹配自如价格雪碧图（300x30 RGBA，10个数字槽）
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import io
import json
import os
import threading
import time
import urllib.parse
from typing import Callable, Dict, List, Optional

import requests
from PIL import Image

CITY_CODE = "310000"  # 上海
LIST_API = "https://m.ziroom.com/wap/room/list.json"

STATIONS = [
    {"id": "shangchenglu",   "name": "商城路",   "full": "商城路站"},
    {"id": "shijidadao",     "name": "世纪大道", "full": "世纪大道站"},
    {"id": "yanggaozhonglu", "name": "杨高中路", "full": "杨高中路站"},
    {"id": "fangdianlu",     "name": "芳甸路",   "full": "芳甸路站"},
    {"id": "lantianlu",      "name": "蓝天路",   "full": "蓝天路站"},
    {"id": "taierzhuanglu",  "name": "台儿庄路", "full": "台儿庄路站"},
    {"id": "jinqiao",        "name": "金桥",     "full": "金桥站", "center": True},
    {"id": "jinjilu",        "name": "金吉路",   "full": "金吉路站"},
    {"id": "gutanglu",       "name": "顾唐路",   "full": "顾唐路站"},
    {"id": "minleilu",       "name": "民雷路",   "full": "民雷路站"},
    {"id": "jinhailu",       "name": "金海路",   "full": "金海路站"},
    {"id": "caolu",          "name": "曹路",     "full": "曹路站"},
]

# 自如价格雪碧图每个 30x30 槽位（alpha > 80 二值化）的精确 MD5 映射
EXACT_MD5_MAP = {
    "bee026fd6726": "1",
    "8a4d499ec1f3": "7",
    "fcbc6103be16": "4",
    "90fec27b792f": "3",
    "f0941b1d415e": "5",
    "3a40e5dd326c": "9",
    "c9402d7cf0b9": "8",
    "d06efe82b5ab": "0",
    "4e73856066ff": "2",
    "350e9693a02c": "6",
}

# 兜底用 10x10 降采样二值模板（防止未来字形微调导致 MD5 失配）
FALLBACK_TEMPLATES = {
    "1": "0001100000000110000001111000000101100000000110000000011000000001100000000110000000011000000000000000",
    "7": "1111110000011111000000001100000001100000000100000000110000000011000000001000000000100000000010000000",
    "4": "0000100000000110000000111000000010100000011010000011001000001111110000000010000000001000000000100000",
    "3": "0011100000011111000011001100000000110000000111000000001100000000011000110001000001111100000011000000",
    "5": "0111110000011111000001000000000111100000011111000000000110000100011000110001000001111100000011000000",
    "9": "0011100000011111000011000100001100011000110001100001111110000011010000010011000001111100000011000000",
    "8": "0011100000011111000001000100000110110000011111000011001100001100011000110001000001111100000011000000",
    "0": "0011100000011111000011000100001100010000110001100011000110001100010000010011000001111100000001000000",
    "2": "0011100000011111000011000100000000010000000011000000011000000011000000011000000011111100000111110000",
    "6": "0011100000011111000001000100001111100000111111000011000100001100011000010001000001111100000001000000",
}

API_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "application/json;version=6",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://m.ziroom.com/SH/search",
}


class PriceSpriteDecoder:
    """线程安全的自如价格雪碧图解码器"""

    def __init__(self) -> None:
        self._cache: Dict[str, List[str]] = {}
        self._lock = threading.Lock()
        self._local = threading.local()

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": "Mozilla/5.0"})
            self._local.session = sess
        return sess

    @staticmethod
    def _normalize_url(raw_url: str) -> str:
        # static8.ziroom.com 在部分环境下 TLS 会直接 EOF，使用 http 更稳定
        if raw_url.startswith("//"):
            return "http:" + raw_url
        if raw_url.startswith("https://static8.ziroom.com"):
            return "http://" + raw_url[len("https://"):]
        return raw_url

    @staticmethod
    def _decode_image(img_bytes: bytes) -> List[str]:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
        w, h = im.size
        sw = w // 10
        digits: List[str] = []
        for i in range(10):
            crop = im.crop((i * sw, 0, (i + 1) * sw, h))
            alpha = crop.split()[3]
            raw_alpha = alpha.tobytes()
            bits = bytes(1 if b > 80 else 0 for b in raw_alpha)
            digest = hashlib.md5(bits).hexdigest()[:12]
            if digest in EXACT_MD5_MAP:
                digits.append(EXACT_MD5_MAP[digest])
            else:
                small = alpha.resize((10, 10))
                vec = "".join("1" if b > 64 else "0" for b in small.tobytes())
                best = min(
                    FALLBACK_TEMPLATES.items(),
                    key=lambda kv: sum(a != b for a, b in zip(vec, kv[1])),
                )[0]
                digits.append(best)
        return digits

    def get_digit_table(self, raw_url: str) -> Optional[List[str]]:
        url = self._normalize_url(raw_url)
        with self._lock:
            if url in self._cache:
                return self._cache[url]

        sess = self._session()
        last_err = None
        for attempt in range(4):
            try:
                resp = sess.get(url, timeout=12)
                if resp.status_code == 200 and resp.content:
                    table = self._decode_image(resp.content)
                    with self._lock:
                        self._cache[url] = table
                    return table
            except Exception as exc:
                last_err = exc
                time.sleep(0.4 * (attempt + 1))
        if last_err:
            print(f"[warn] 价格雪碧图下载失败 {url}: {last_err}")
        return None

    def decode_price(self, price_field) -> Optional[int]:
        if isinstance(price_field, (int, float)):
            return int(price_field)
        if isinstance(price_field, str) and price_field.isdigit():
            return int(price_field)
        if not isinstance(price_field, list) or len(price_field) < 2:
            return None
        sprite_url, indices = price_field[0], price_field[1]
        if not sprite_url or not isinstance(indices, list):
            return None
        table = self.get_digit_table(sprite_url)
        if not table:
            return None
        try:
            digits = "".join(table[int(idx)] for idx in indices)
            return int(digits)
        except Exception:
            return None


def _request_json(session: requests.Session, url: str, params: dict, retries: int = 4) -> dict:
    last_err = None
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"请求失败 {params}: {last_err}")


def crawl_station(
    station: dict,
    decoder: PriceSpriteDecoder,
    max_pages: int = 13,
) -> dict:
    """抓取单个站点周边房源，并按小区聚合"""
    session = requests.Session()
    session.headers.update(API_HEADERS)

    keyword = station["full"]
    seen_ids = set()
    rooms: List[dict] = []

    for page in range(1, max_pages + 1):
        data = _request_json(
            session,
            LIST_API,
            {"city_code": CITY_CODE, "keywords": keyword, "page": page},
        )
        batch = (data.get("data") or {}).get("rooms") or []
        if not batch:
            break
        for rm in batch:
            rid = str(rm.get("id", ""))
            if not rid or rid in seen_ids:
                continue
            seen_ids.add(rid)
            price = decoder.decode_price(rm.get("price"))
            if price is None or price <= 0:
                continue
            raw_tt = str(rm.get("type_text") or "").strip()
            base_type = "合租" if rm.get("type") == 1 else "整租"
            if not raw_tt or raw_tt.isdigit():
                type_text = base_type
            elif raw_tt.endswith("1") and "合租" not in raw_tt and "整租" not in raw_tt:
                type_text = raw_tt[:-1] + base_type
            else:
                type_text = raw_tt
            floor_str = ""
            if rm.get("floor") and rm.get("floor_total"):
                floor_str = f"{rm['floor']}/{rm['floor_total']}层"
            tags = [t.get("title", "") for t in (rm.get("tags") or []) if t.get("title")]
            comm_name = rm.get("resblock_name") or "未知小区"
            rooms.append(
                {
                    "id": rid,
                    "code": rm.get("code") or "",
                    "name": rm.get("name", ""),
                    "community": comm_name,
                    "type": type_text,
                    "price": price,
                    "area": str(rm.get("area") or ""),
                    "face": rm.get("face") or "",
                    "floor": floor_str,
                    "subway": rm.get("subway_station_info") or "",
                    "tags": tags[:4],
                    "url": "https://m.ziroom.com/SH/search?keywords="
                    + urllib.parse.quote(comm_name),
                }
            )
        if len(batch) < 10:
            break

    # 按小区聚合
    comm_map: Dict[str, List[dict]] = {}
    for rm in rooms:
        comm_map.setdefault(rm["community"], []).append(rm)

    communities = []
    for cname, crooms in comm_map.items():
        crooms.sort(key=lambda x: x["price"])
        prices = [r["price"] for r in crooms]
        communities.append(
            {
                "name": cname,
                "count": len(crooms),
                "price": min(prices),
                "max_price": max(prices),
                "rooms": crooms,
            }
        )
    communities.sort(key=lambda c: (-c["count"], c["price"], c["name"]))

    all_prices = [r["price"] for r in rooms]
    return {
        "id": station["id"],
        "name": station["name"],
        "full": station["full"],
        "center": bool(station.get("center", False)),
        "count": len(rooms),
        "price": min(all_prices) if all_prices else 0,
        "max_price": max(all_prices) if all_prices else 0,
        "avg_price": round(sum(all_prices) / len(all_prices)) if all_prices else 0,
        "communities": communities,
    }


def crawl_all(
    max_pages: int = 13,
    workers: int = 4,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """并发抓取全部 12 个站点"""
    decoder = PriceSpriteDecoder()
    results_by_id: Dict[str, dict] = {}
    total = len(STATIONS)
    done = 0
    lock = threading.Lock()

    def _work(st: dict) -> dict:
        nonlocal done
        res = crawl_station(st, decoder, max_pages=max_pages)
        with lock:
            done += 1
            if on_progress:
                on_progress(done, total, st["full"])
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_work, st): st for st in STATIONS}
        for fut in concurrent.futures.as_completed(futs):
            st = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                print(f"[error] 抓取 {st['full']} 失败: {exc}")
                res = {
                    "id": st["id"],
                    "name": st["name"],
                    "full": st["full"],
                    "center": bool(st.get("center", False)),
                    "count": 0,
                    "price": 0,
                    "max_price": 0,
                    "avg_price": 0,
                    "communities": [],
                    "error": str(exc),
                }
            results_by_id[st["id"]] = res

    ordered = [results_by_id[st["id"]] for st in STATIONS]
    all_prices = [
        rm["price"]
        for st in ordered
        for c in st["communities"]
        for rm in c["rooms"]
    ]
    unique_ids = {
        rm["id"]
        for st in ordered
        for c in st["communities"]
        for rm in c["rooms"]
    }
    tz_cn = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz_cn)
    return {
        "updated_at": now.strftime("%Y年%m月%d日 %H:%M"),
        "updated_iso": now.isoformat(timespec="seconds"),
        "source": "自如实时抓取 (m.ziroom.com)",
        "max_pages_per_station": max_pages,
        "summary": {
            "total_rooms": sum(st["count"] for st in ordered),
            "unique_rooms": len(unique_ids),
            "min_price": min(all_prices) if all_prices else 0,
            "max_price": max(all_prices) if all_prices else 0,
            "station_count": len(ordered),
        },
        "stations": ordered,
    }


def export_standalone_html(data: dict, template_path: str, output_path: str) -> None:
    """把最新抓取数据内嵌到 index.html，导出独立可分享的离线快照"""
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    marker = "/*__EMBEDDED_DATA_SLOT__*/"
    injection = f"window.__EMBEDDED_DATA__ = {payload};"
    if marker in html:
        html = html.replace(marker, injection, 1)
    else:
        html = html.replace("<script>", f"<script>\n{injection}\n", 1)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)


def main() -> None:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="上海9号线金桥周边自如房源爬虫")
    parser.add_argument("--max-pages", type=int, default=13, help="每站最多抓取页数（每页10套，默认13）")
    parser.add_argument("--workers", type=int, default=4, help="并发线程数（默认4）")
    parser.add_argument(
        "--out",
        default=os.path.join(base_dir, "data.json"),
        help="输出 JSON 数据路径（默认 data.json）",
    )
    parser.add_argument(
        "--min-rooms",
        type=int,
        default=0,
        help="最少房源数校验阈值，低于此值不覆盖输出文件（用于 CI 防护）",
    )
    parser.add_argument(
        "--export-html",
        default="",
        help="可选：同时导出一份包含实时数据的独立 HTML 快照路径",
    )
    args = parser.parse_args()

    t0 = time.time()
    print(f"开始抓取上海9号线 12 个站点自如实时房源（每站最多 {args.max_pages} 页）...")

    def _progress(done: int, total: int, name: str) -> None:
        print(f"  [{done:2d}/{total}] {name} 完成")

    data = crawl_all(max_pages=args.max_pages, workers=args.workers, on_progress=_progress)
    elapsed = time.time() - t0
    sm = data["summary"]
    if args.min_rooms > 0 and sm["total_rooms"] < args.min_rooms:
        raise SystemExit(
            f"[abort] 抓取房源数 {sm['total_rooms']} 低于阈值 {args.min_rooms}，保留原有数据不覆盖。"
        )
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(
        f"\n抓取完成（耗时 {elapsed:.1f}s）！总计 {sm['total_rooms']} 套（去重 {sm['unique_rooms']} 套），"
        f"价格区间 ¥{sm['min_price']:,} ~ ¥{sm['max_price']:,}/月"
    )
    for st in data["stations"]:
        print(
            f"  {st['full']:5s}: {st['count']:3d} 套 | {len(st['communities']):2d} 个小区 | "
            f"¥{st['price']:,} ~ ¥{st['max_price']:,}/月"
        )

    if args.export_html:
        tpl = os.path.join(base_dir, "index.html")
        export_standalone_html(data, tpl, args.export_html)
        print(f"\n已导出独立 HTML 快照：{args.export_html}")


if __name__ == "__main__":
    main()

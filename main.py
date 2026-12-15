#!/usr/bin/env python3
"""
HarbourBO — Hong Kong Real-Time Box Office & Advance Booking Tracker
===================================================================
Standard-library Python 3.11+ automated collector fetching live HKMovie6
box office telemetry and WMOOV seat-by-seat advance booking schedules across
all Hong Kong cinema circuits.

Generates ultra-compact, daywise incrementally merged JSON files:
  - data/boxoffice/{ddmmyyyy}.json
  - data/advance/{ddmmyyyy}.json
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import html as html_lib
import json
from pathlib import Path
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

HK_TZ = ZoneInfo("Asia/Hong_Kong")
HKMOVIE6_ORIGIN = "https://hkmovie6.com"
WMOOV_ORIGIN = "https://wmoov.com"
ALLOWED_HOSTS = frozenset({"hkmovie6.com", "wmoov.com"})
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
BOXOFFICE_DIR = DATA_DIR / "boxoffice"
ADVANCE_DIR = DATA_DIR / "advance"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def hk_now() -> datetime:
    return datetime.now(HK_TZ)


def iso_to_ddmmyyyy(iso_date: str) -> str:
    if not DATE_RE.match(iso_date):
        raise ValueError(f"Invalid ISO date format (expected YYYY-MM-DD): {iso_date}")
    yyyy, mm, dd = iso_date.split("-")
    return f"{dd}{mm}{yyyy}"


def validate_allowed_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Blocked non-HTTPS or malformed URL: {url}")
    if parsed.hostname.lower() not in ALLOWED_HOSTS:
        raise ValueError(f"Blocked unallowlisted host: {parsed.hostname}")
    return url


def save_compact_json(path: Path, payload: dict) -> int:
    resolved = path.resolve()
    base = DATA_DIR.resolve()
    if base not in resolved.parents:
        raise ValueError(f"Refusing to write outside data directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    resolved.write_text(raw, encoding="utf-8")
    return len(raw.encode("utf-8"))


def load_json_if_exists(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def http_get_text(url: str, timeout: int = 15) -> str:
    validate_allowed_url(url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


# =============================================================================
# Protobuf & gRPC-Web Helpers (HKMovie6 Live Telemetry)
# =============================================================================

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            break
        shift += 7
    return val, pos


def parse_proto(buf: bytes) -> dict[int, list]:
    fields: dict[int, list] = {}
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            val = struct.unpack_from("<d", buf, pos)[0]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            val = struct.unpack_from("<f", buf, pos)[0]
            pos += 4
        else:
            break
        fields.setdefault(field_num, []).append(val)
    return fields


def p_num(m: dict[int, list], f: int, default: int = 0) -> int:
    vals = m.get(f)
    if not vals:
        return default
    return int(vals[0]) if isinstance(vals[0], (int, float)) else default


def p_str(m: dict[int, list], f: int, default: str = "") -> str:
    vals = m.get(f)
    if not vals or not isinstance(vals[0], (bytes, bytearray)):
        return default
    return bytes(vals[0]).decode("utf-8", errors="replace")


def p_msg(m: dict[int, list], f: int) -> dict[int, list] | None:
    vals = m.get(f)
    if not vals or not isinstance(vals[0], (bytes, bytearray)):
        return None
    return parse_proto(bytes(vals[0]))


def p_msg_list(m: dict[int, list], f: int) -> list[dict[int, list]]:
    vals = m.get(f) or []
    return [parse_proto(bytes(v)) for v in vals if isinstance(v, (bytes, bytearray))]


def decode_grpc_web_text(b64_text: str) -> bytes:
    raw = base64.b64decode(b64_text)
    chunks: list[bytes] = []
    offset = 0
    while offset + 5 <= len(raw):
        flag = raw[offset]
        length = struct.unpack_from(">I", raw, offset + 1)[0]
        if offset + 5 + length > len(raw):
            break
        if flag == 0:
            chunks.append(raw[offset + 5 : offset + 5 + length])
        offset += 5 + length
    return b"".join(chunks)


def get_hkmovie6_token() -> str:
    url = f"{HKMOVIE6_ORIGIN}/m6-api/userpb.API/Anonymous"
    validate_allowed_url(url)
    req = urllib.request.Request(
        url,
        data=b"AAAAAAA=",
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/grpc-web-text",
            "Accept": "application/grpc-web-text",
            "x-grpc-web": "1",
            "Type": "application/grpc",
            "language": "zhHK",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = decode_grpc_web_text(resp.read().decode("ascii"))
    match = re.search(
        r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
        payload.decode("utf-8", errors="ignore"),
    )
    if not match:
        raise RuntimeError("Failed to obtain HKMovie6 anonymous JWT token")
    return match.group(0)


def call_hkmovie6_rpc(method: str, token: str) -> dict[int, list]:
    if not re.match(r"^[A-Za-z0-9_]+$", method):
        raise ValueError(f"Invalid HKMovie6 RPC method: {method}")
    url = f"{HKMOVIE6_ORIGIN}/m6-api/mvpb.MovieX/{method}"
    validate_allowed_url(url)
    req = urllib.request.Request(
        url,
        data=b"AAAAAAA=",
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/grpc-web-text",
            "Accept": "application/grpc-web-text",
            "x-grpc-web": "1",
            "Type": "application/grpc",
            "language": "zhHK",
            "authorization": token,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = decode_grpc_web_text(resp.read().decode("ascii"))
    return parse_proto(payload)


def parse_top_ranking(proto: dict[int, list]) -> tuple[str, list[dict]]:
    date_str = p_str(proto, 2)
    items = []
    for m in p_msg_list(proto, 1):
        name_msg = p_msg(m, 4)
        items.append(
            {
                "today": p_num(m, 1),
                "total": p_num(m, 2),
                "id": p_str(m, 3),
                "zh": p_str(name_msg, 1) if name_msg else "",
                "en": p_str(name_msg, 2) if name_msg else "",
                "day": p_num(m, 6),
                "calc": p_num(m, 7),
            }
        )
    return date_str, items


# =============================================================================
# Mode 1: Live Today Box Office -> data/boxoffice/{ddmmyyyy}.json
# =============================================================================

def run_boxoffice() -> None:
    now = hk_now()
    token = get_hkmovie6_token()

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_sum = pool.submit(call_hkmovie6_rpc, "RankingSummaryDetailToday", token)
        f_bo = pool.submit(call_hkmovie6_rpc, "TopBoxOfficeToday", token)
        f_att = pool.submit(call_hkmovie6_rpc, "TopAttendanceToday", token)
        f_sh = pool.submit(call_hkmovie6_rpc, "TopShowCountToday", token)

        sum_proto = f_sum.result()
        bo_proto = f_bo.result()
        att_proto = f_att.result()
        sh_proto = f_sh.result()

    tot_msg = p_msg(sum_proto, 1)
    total_bo = p_num(tot_msg, 1) if tot_msg else 0
    total_adm = p_num(tot_msg, 2) if tot_msg else 0
    total_sh = p_num(tot_msg, 3) if tot_msg else 0
    raw_date = p_str(sum_proto, 3) or p_str(sum_proto, 2) or now.strftime("%Y-%m-%d")
    market_date = raw_date if DATE_RE.match(raw_date) else now.strftime("%Y-%m-%d")

    _, bo_items = parse_top_ranking(bo_proto)
    _, att_items = parse_top_ranking(att_proto)
    _, sh_items = parse_top_ranking(sh_proto)

    movies_by_id: dict[str, dict] = {}

    def ensure_movie(it: dict) -> dict:
        mid = it["id"]
        if mid not in movies_by_id:
            movies_by_id[mid] = {
                "id": mid,
                "zh": it["zh"],
                "en": it["en"],
                "day": it["day"],
                "bo": 0,
                "calc": 0,
                "tot": 0,
                "adm": 0,
                "totAdm": 0,
                "sh": 0,
                "totSh": 0,
            }
        rec = movies_by_id[mid]
        if not rec["en"] and it["en"]:
            rec["en"] = it["en"]
        if it["day"] > rec["day"]:
            rec["day"] = it["day"]
        return rec

    for it in bo_items:
        r = ensure_movie(it)
        r["bo"] = it["today"]
        r["calc"] = it["calc"]
        r["tot"] = it["total"]

    for it in att_items:
        r = ensure_movie(it)
        r["adm"] = it["today"]
        r["totAdm"] = it["total"]

    for it in sh_items:
        r = ensure_movie(it)
        r["sh"] = it["today"]
        r["totSh"] = it["total"]

    out_path = BOXOFFICE_DIR / f"{iso_to_ddmmyyyy(market_date)}.json"
    existing = load_json_if_exists(out_path)

    # Merge / Update existing daywise record so earlier films & high-water metrics persist
    if existing and isinstance(existing.get("m"), list):
        prev_map = {m["id"]: m for m in existing["m"] if isinstance(m, dict) and "id" in m}
        for mid, prev in prev_map.items():
            if mid not in movies_by_id:
                movies_by_id[mid] = prev
            else:
                cur = movies_by_id[mid]
                for field in ("bo", "calc", "tot", "adm", "totAdm", "sh", "totSh"):
                    if cur[field] == 0 and prev.get(field, 0) > 0:
                        cur[field] = prev[field]

        prev_t = existing.get("t", {})
        total_bo = max(total_bo, int(prev_t.get("bo", 0)))
        total_adm = max(total_adm, int(prev_t.get("adm", 0)))
        total_sh = max(total_sh, int(prev_t.get("sh", 0)))
        hist = list(existing.get("hist", []))
    else:
        hist = []

    hhmm = now.strftime("%H:%M")
    snap = [hhmm, total_bo, total_adm, total_sh]
    if not hist or hist[-1][1:] != snap[1:]:
        hist.append(snap)

    sorted_movies = sorted(
        movies_by_id.values(),
        key=lambda x: (x["bo"], x["adm"], x["sh"]),
        reverse=True,
    )

    compact_movies = []
    for m in sorted_movies:
        entry = {
            "id": m["id"],
            "zh": m["zh"],
            "day": m["day"],
            "bo": m["bo"],
            "tot": m["tot"],
            "adm": m["adm"],
            "sh": m["sh"],
        }
        if m.get("en") and m["en"] != m["zh"]:
            entry["en"] = m["en"]
        if m.get("calc"):
            entry["calc"] = m["calc"]
        if m.get("totAdm"):
            entry["totAdm"] = m["totAdm"]
        if m.get("totSh"):
            entry["totSh"] = m["totSh"]
        compact_movies.append(entry)

    payload = {
        "d": market_date,
        "u": now.isoformat(timespec="seconds"),
        "t": {"bo": total_bo, "adm": total_adm, "sh": total_sh},
        "hist": hist,
        "m": compact_movies,
    }

    size_bytes = save_compact_json(out_path, payload)
    print(
        f"[boxoffice] {out_path.relative_to(ROOT_DIR)} | "
        f"HK${total_bo:,} | {total_adm:,} adm | {total_sh:,} shows | "
        f"{len(compact_movies)} films | {size_bytes:,} bytes"
    )


# =============================================================================
# Mode 2: Advance Booking (All Available Dates) -> data/advance/{ddmmyyyy}.json
# =============================================================================

def strip_tags(s: str) -> str:
    return html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s))).strip()


def classify_circuit(cinema_name: str) -> str:
    n = cinema_name.lower()
    if "英皇" in cinema_name or "emperor" in n:
        return "Emperor"
    if (
        "百老匯" in cinema_name
        or "broadway" in n
        or "movie movie" in n
        or "palace" in n
        or "b+ cinema" in n
        or "premiere" in n
        or "my cinema" in n
    ):
        return "Broadway"
    if (
        "mcl" in n
        or "movie town" in n
        or "star cinema" in n
        or "festival grand" in n
        or "k11 art house" in n
    ):
        return "MCL"
    if "嘉禾" in cinema_name or "golden harvest" in n or "the sky" in n or "stage" in n:
        return "GoldenHarvest"
    if "影藝" in cinema_name or "cineart" in n or "cine-art" in n:
        return "CineArt"
    if "cgv" in n:
        return "CGV"
    if "cinema city" in n or "朗豪坊" in cinema_name or "candy park" in n:
        return "CinemaCity"
    if "新寶" in cinema_name or "總統" in cinema_name or "凱都" in cinema_name:
        return "Newport"
    if "acx" in n or "lumen" in n or "高先" in cinema_name or "golden scene" in n or "m+" in n:
        return "Boutique"
    return "Other"


def fetch_wmoov_catalog() -> list[dict]:
    catalog: dict[str, dict] = {}
    for path, is_up in (("/movie/showing", False), ("/movie/upcoming", True)):
        try:
            page = http_get_text(f"{WMOOV_ORIGIN}{path}")
        except (urllib.error.URLError, TimeoutError):
            continue
        blocks = page.split('<div class="each">')
        for block in blocks[1:]:
            m = re.search(
                r'<h3>[\s\S]*?<a href="/movie/details/(\d+)"[^>]*>([\s\S]*?)</a>',
                block,
            )
            if not m:
                continue
            wid = m.group(1)
            if wid not in catalog:
                catalog[wid] = {
                    "wid": wid,
                    "zh": strip_tags(m.group(2)),
                    "up": is_up,
                }
    return list(catalog.values())


def parse_wmoov_showtimes(wid: str, zh: str, date_str: str) -> tuple[list[str], list[dict]]:
    url = f"{WMOOV_ORIGIN}/movie/showtimes/{wid}?date={urllib.parse.quote(date_str)}"
    try:
        page = http_get_text(url, timeout=15)
    except (urllib.error.URLError, TimeoutError):
        return [], []

    dates: list[str] = []
    sel = re.search(r'<select id="showtimes_option"[\s\S]*?</select>', page)
    if sel:
        for d in re.findall(r'value="(\d{4}-\d{2}-\d{2})"', sel.group(0)):
            if d not in dates:
                dates.append(d)

    tbl = re.search(r'<table id="showtimes_list"[\s\S]*?</table>', page)
    if not tbl:
        return dates, []

    tbody = re.search(r"<tbody>([\s\S]*?)</tbody>", tbl.group(0))
    body_html = tbody.group(1) if tbody else tbl.group(0)
    rows = re.findall(r"<tr[\s\S]*?</tr>", body_html)

    screenings: list[dict] = []
    for row in rows:
        tds = re.findall(r"<td[\s\S]*?</td>", row)
        if len(tds) < 5:
            continue

        cm = re.search(r"<a[^>]*>([\s\S]*?)</a>", tds[0])
        cinema_name = strip_tags(cm.group(1)) if cm else strip_tags(tds[0])
        hm = re.search(r"<em>([\s\S]*?)</em>", tds[0])
        house = strip_tags(hm.group(1)) if hm else ""

        fmt = strip_tags(tds[1]) or "2D"

        sm = re.search(r"<del>(\d+)</del>", tds[2])
        sort_key = sm.group(1) if sm else ""
        hhmm = sort_key[8:12] if len(sort_key) >= 12 else strip_tags(tds[2])

        tm = re.search(r'title="([^"]*)"', tds[3])
        seat_title = html_lib.unescape(tm.group(1)) if tm else ""
        sm_seats = re.search(r"在(\d+)個座位中剩餘(\d+)個", seat_title)
        cap = int(sm_seats.group(1)) if sm_seats else 0
        rem = int(sm_seats.group(2)) if sm_seats else 0
        sold = max(0, cap - rem) if cap > 0 else 0

        pm = re.search(r"\$(\d+)", tds[4])
        price = int(pm.group(1)) if pm else 0
        rev = sold * price if price > 0 else 0

        screenings.append(
            {
                "wid": wid,
                "zh": zh,
                "cinema": cinema_name,
                "house": house,
                "fmt": fmt,
                "hhmm": hhmm,
                "price": price,
                "cap": cap,
                "sold": sold,
                "rev": rev,
            }
        )

    return dates, screenings


def run_advance(target_dates: list[str] | None = None, max_movies: int = 0) -> None:
    now = hk_now()
    catalog = fetch_wmoov_catalog()
    if not catalog:
        raise RuntimeError("No movies discovered from WMOOV catalog")

    if max_movies > 0:
        catalog = catalog[:max_movies]

    today_str = now.strftime("%Y-%m-%d")

    if not target_dates:
        discovered_dates: set[str] = {today_str}
        probe_movies = catalog[:3]
        for pm in probe_movies:
            ds, _ = parse_wmoov_showtimes(pm["wid"], pm["zh"], today_str)
            discovered_dates.update(ds)
        dates_to_fetch = sorted(discovered_dates)
    else:
        dates_to_fetch = target_dates

    for date_str in dates_to_fetch:
        fetched_screenings: list[dict] = []
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = {
                pool.submit(parse_wmoov_showtimes, m["wid"], m["zh"], date_str): m
                for m in catalog
            }
            for fut in as_completed(futures):
                try:
                    _, scr = fut.result()
                    if scr:
                        fetched_screenings.extend(scr)
                except Exception:
                    continue

        out_path = ADVANCE_DIR / f"{iso_to_ddmmyyyy(date_str)}.json"
        existing = load_json_if_exists(out_path)

        cinemas: list[str] = list(existing.get("c", [])) if existing else []
        cinema_idx = {name: i for i, name in enumerate(cinemas)}

        formats: list[str] = list(existing.get("f", [])) if existing else []
        format_idx = {name: i for i, name in enumerate(formats)}

        movie_names: dict[str, str] = {}
        if existing and isinstance(existing.get("m"), dict):
            for wid, m_info in existing["m"].items():
                if isinstance(m_info, dict) and m_info.get("zh"):
                    movie_names[wid] = m_info["zh"]
        for m in catalog:
            movie_names[m["wid"]] = m["zh"]

        shows_map: dict[str, list[int]] = (
            dict(existing.get("s", {})) if existing and isinstance(existing.get("s"), dict) else {}
        )

        for scr in fetched_screenings:
            cname = scr["cinema"]
            if cname not in cinema_idx:
                cinema_idx[cname] = len(cinemas)
                cinemas.append(cname)
            c_i = cinema_idx[cname]

            fname = scr["fmt"]
            if fname not in format_idx:
                format_idx[fname] = len(formats)
                formats.append(fname)
            f_i = format_idx[fname]

            skey = f"{scr['wid']}|{c_i}|{scr['house']}|{scr['hhmm']}"
            prev = shows_map.get(skey)

            new_cap = scr["cap"]
            new_sold = scr["sold"]
            new_price = scr["price"]
            new_rev = scr["rev"]

            if prev:
                old_f, old_price, old_cap, old_sold, old_rev = prev
                eff_price = new_price if new_price > 0 else old_price
                eff_cap = new_cap if new_cap > 0 else old_cap
                eff_sold = new_sold if new_cap > 0 else old_sold
                if new_cap == 0 and old_sold > 0:
                    eff_sold = old_sold
                eff_rev = eff_sold * eff_price if eff_price > 0 else old_rev
                shows_map[skey] = [f_i if fname else old_f, eff_price, eff_cap, eff_sold, eff_rev]
            else:
                shows_map[skey] = [f_i, new_price, new_cap, new_sold, new_rev]

        if not shows_map:
            print(f"[advance] {date_str}: 0 shows published yet, skipping file write.")
            continue

        tot_sh = len(shows_map)
        tot_cap = 0
        tot_sold = 0
        tot_rev = 0

        m_agg: dict[str, list[int]] = {}
        circ_agg: dict[str, list] = {}

        for skey, vals in shows_map.items():
            wid, c_i_str, _, _ = skey.split("|", 3)
            _, price, cap, sold, rev = vals
            tot_cap += cap
            tot_sold += sold
            tot_rev += rev

            ma = m_agg.setdefault(wid, [0, 0, 0, 0])
            ma[0] += 1
            ma[1] += cap
            ma[2] += sold
            ma[3] += rev

            cname = cinemas[int(c_i_str)]
            circ = classify_circuit(cname)
            ca = circ_agg.setdefault(circ, [set(), 0, 0, 0, 0])
            ca[0].add(cname)
            ca[1] += 1
            ca[2] += cap
            ca[3] += sold
            ca[4] += rev

        occ = round((tot_sold / tot_cap) * 100, 1) if tot_cap > 0 else 0.0

        movies_out: dict[str, dict] = {}
        for wid, (sh, cap, sold, rev) in sorted(
            m_agg.items(), key=lambda kv: (kv[1][3], kv[1][2]), reverse=True
        ):
            movies_out[wid] = {
                "zh": movie_names.get(wid, wid),
                "sh": sh,
                "cap": cap,
                "sold": sold,
                "rev": rev,
                "occ": round((sold / cap) * 100, 1) if cap > 0 else 0.0,
            }

        circ_out: dict[str, list[int]] = {
            circ: [len(v[0]), v[1], v[2], v[3], v[4]]
            for circ, v in sorted(circ_agg.items(), key=lambda kv: kv[1][4], reverse=True)
        }

        hist = list(existing.get("hist", [])) if existing else []
        snap = [now.strftime("%H:%M"), tot_sh, tot_sold, tot_cap, tot_rev]
        if not hist or hist[-1][1:] != snap[1:]:
            hist.append(snap)

        payload = {
            "d": date_str,
            "u": now.isoformat(timespec="seconds"),
            "t": {
                "sh": tot_sh,
                "cap": tot_cap,
                "sold": tot_sold,
                "occ": occ,
                "rev": tot_rev,
            },
            "hist": hist,
            "m": movies_out,
            "circ": circ_out,
            "c": cinemas,
            "f": formats,
            "s": shows_map,
        }

        size_bytes = save_compact_json(out_path, payload)
        print(
            f"[advance] {out_path.relative_to(ROOT_DIR)} | "
            f"{tot_sh:,} shows | {tot_sold:,}/{tot_cap:,} sold ({occ}%) | "
            f"HK${tot_rev:,} | {len(movies_out)} films | {size_bytes:,} bytes"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="HarbourBO Hong Kong Box Office & Advance Booking Collector")
    parser.add_argument(
        "--mode",
        choices=["boxoffice", "advance", "all"],
        default="all",
        help="Collection mode (default: all)",
    )
    parser.add_argument(
        "--date",
        default="",
        help="Optional single date YYYY-MM-DD for advance mode",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=0,
        help="Optional number of days starting today (HKT) for advance mode",
    )
    parser.add_argument(
        "--max-movies",
        type=int,
        default=0,
        help="Optional cap on WMOOV movies to scan (0 = all showing + upcoming)",
    )
    args = parser.parse_args()

    if args.mode in ("boxoffice", "all"):
        run_boxoffice()

    if args.mode in ("advance", "all"):
        target_dates: list[str] | None = None
        if args.date:
            if not DATE_RE.match(args.date):
                raise SystemExit("Invalid --date format, expected YYYY-MM-DD")
            target_dates = [args.date]
        elif args.days > 0:
            base = hk_now().date()
            target_dates = [(base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(args.days)]
        run_advance(target_dates=target_dates, max_movies=args.max_movies)

    return 0


if __name__ == "__main__":
    sys.exit(main())

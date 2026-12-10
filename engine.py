from datetime import datetime, timezone, timedelta
import html as html_lib
import json
import re
import threading
import time
import requests

IST = timezone(timedelta(hours=5, minutes=30))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

HTML_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.cricbuzz.com/",
}

API_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.cricbuzz.com/",
}

_CACHE = {}
_CACHE_LOCK = threading.Lock()


def cache_get(key: str):
    now = time.time()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and item["exp"] > now:
            return item["val"]
        if item:
            del _CACHE[key]
    return None


def cache_set(key: str, val, ttl: int):
    with _CACHE_LOCK:
        if len(_CACHE) > 800:
            # Evict oldest 150 entries when cache grows large
            for old_k in list(_CACHE.keys())[:150]:
                del _CACHE[old_k]
        _CACHE[key] = {"val": val, "exp": time.time() + ttl}


def format_ist(epoch_val) -> str:
    if not epoch_val:
        return "Date TBA"
    try:
        ts = int(epoch_val)
        if ts > 10**11:
            ts = ts / 1000.0
        dt = datetime.fromtimestamp(ts, tz=IST)
        return dt.strftime("%d %b %Y, %I:%M %p IST")
    except Exception:
        return str(epoch_val)


def clean_str(val) -> str:
    if not isinstance(val, str) or val.startswith("$"):
        return ""
    return val.strip()


def extract_image_id(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    img_details = obj.get("imageDetails")
    if isinstance(img_details, dict) and img_details.get("imageId"):
        val = str(img_details["imageId"]).strip()
        if val.isdigit():
            return val
    for key in ("imageId", "faceImageId", "teamImageId"):
        val = obj.get(key)
        if val is not None and str(val).strip().isdigit():
            return str(val).strip()
    return ""


def proxy_flag_path(image_id: str) -> str:
    return f"/api/v1/asset/flag/{image_id}" if image_id else ""


def proxy_player_path(image_id: str) -> str:
    return f"/api/v1/asset/player/{image_id}" if image_id else ""


def fetch_proxied_asset(kind: str, image_id: str) -> tuple[bytes, str] | None:
    if not image_id or not image_id.isdigit():
        return None
    cache_key = f"asset:{kind}:{image_id}"
    cached = cache_get(cache_key)
    if cached:
        return cached

    if kind == "flag":
        upstream = f"https://static.cricbuzz.com/a/img/v1/0x0/i1/c{image_id}/flag.jpg"
    else:
        upstream = f"https://static.cricbuzz.com/a/img/v1/i1/c{image_id}/player.jpg?d=low&p=gthumb"

    try:
        r = requests.get(upstream, headers=API_HEADERS, timeout=10)
        if r.status_code == 200 and r.content:
            ctype = r.headers.get("Content-Type", "image/jpeg")
            result = (r.content, ctype)
            cache_set(cache_key, result, ttl=86400)
            return result
    except Exception:
        pass
    return None


def parse_rsc_stream(page_html: str) -> tuple[str, dict]:
    parts = []
    for m in re.finditer(r'self\.__next_f\.push\(\[\s*\d+\s*,\s*("(?:\\.|[^"\\])*")\s*\]\)', page_html):
        try:
            decoded = json.loads(m.group(1))
            if isinstance(decoded, str):
                parts.append(decoded)
        except Exception:
            continue

    stream = "".join(parts)
    chunks = {}
    decoder = json.JSONDecoder()
    pos = 0
    n = len(stream)

    while pos < n:
        while pos < n and stream[pos] in "\r\n\t ":
            pos += 1
        if pos >= n:
            break

        hdr = re.match(r"([0-9a-fA-F]+):", stream[pos:])
        if not hdr:
            nl = stream.find("\n", pos)
            pos = nl + 1 if nl != -1 else n
            continue

        cid = hdr.group(1)
        pos += hdr.end()
        if pos >= n:
            break

        if stream[pos] == "T":
            t_match = re.match(r"T([0-9a-fA-F]+),", stream[pos:])
            if t_match:
                t_len = int(t_match.group(1), 16)
                t_start = pos + t_match.end()
                chunks[cid] = stream[t_start : t_start + t_len]
                pos = t_start + t_len
                continue

        if stream[pos] in '[{"':
            try:
                val, end_idx = decoder.raw_decode(stream, pos)
                chunks[cid] = val
                pos = end_idx
                continue
            except Exception:
                pass

        nl = stream.find("\n", pos)
        pos = nl + 1 if nl != -1 else n

    return stream, chunks


def resolve_rsc(obj, chunks: dict, depth: int = 0):
    if depth > 14:
        return obj
    if isinstance(obj, str):
        if obj.startswith("$"):
            ref = obj[2:] if obj[:2] in ("$L", "$@") else obj[1:]
            if ref in chunks:
                return resolve_rsc(chunks[ref], chunks, depth + 1)
        return obj
    if isinstance(obj, list):
        return [resolve_rsc(x, chunks, depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {k: resolve_rsc(v, chunks, depth + 1) for k, v in obj.items()}
    return obj


def extract_all_by_key(stream: str, chunks: dict, key: str) -> list:
    decoder = json.JSONDecoder()
    found = []
    pattern = re.compile(rf'"{re.escape(key)}"\s*:')
    for m in pattern.finditer(stream):
        idx = m.end()
        while idx < len(stream) and stream[idx] in " \t\r\n":
            idx += 1
        if idx >= len(stream) or stream[idx] not in '[{"':
            continue
        try:
            raw_val, _ = decoder.raw_decode(stream, idx)
            found.append(resolve_rsc(raw_val, chunks))
        except Exception:
            continue
    return found


def format_innings_score(score_obj: dict) -> str:
    if not score_obj or not isinstance(score_obj, dict):
        return ""
    parts = []
    for key in ("inngs1", "inngs2"):
        inn = score_obj.get(key)
        if isinstance(inn, dict) and inn.get("runs") is not None:
            runs = inn.get("runs", 0)
            wkts = inn.get("wickets")
            overs = inn.get("overs")
            w_str = f"/{wkts}" if wkts is not None and int(wkts) < 10 else ""
            o_str = f" ({overs} ov)" if overs is not None else ""
            parts.append(f"{runs}{w_str}{o_str}")
    return " & ".join(parts)


def parse_page_matches(type_matches: list, slug_map: dict) -> list:
    results = []
    seen_ids = set()
    for type_block in type_matches or []:
        if not isinstance(type_block, dict):
            continue
        match_type_cat = type_block.get("matchType", "")
        for series_block in type_block.get("seriesMatches", []):
            if not isinstance(series_block, dict):
                continue
            wrapper = series_block.get("seriesAdWrapper") or series_block
            if not isinstance(wrapper, dict) or "matches" not in wrapper:
                continue
            series_name = wrapper.get("seriesName", "")
            for m in wrapper.get("matches", []):
                info = m.get("matchInfo", {})
                mid = info.get("matchId")
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)

                score = m.get("matchScore", {}) or {}
                t1 = info.get("team1", {})
                t2 = info.get("team2", {})
                t1_img = extract_image_id(t1)
                t2_img = extract_image_id(t2)

                venue_info = info.get("venueInfo", {})
                venue_str = ", ".join(
                    x for x in [venue_info.get("ground"), venue_info.get("city")] if x
                )
                default_slug = f"{t1.get('teamSName', 't1')}-vs-{t2.get('teamSName', 't2')}".lower()
                default_slug = re.sub(r"[^a-z0-9\-]", "", default_slug) or "match"

                results.append(
                    {
                        "matchId": mid,
                        "slug": slug_map.get(str(mid), default_slug),
                        "category": match_type_cat,
                        "seriesName": info.get("seriesName") or series_name,
                        "matchDesc": info.get("matchDesc", ""),
                        "matchFormat": info.get("matchFormat", ""),
                        "state": info.get("state", ""),
                        "status": info.get("status", ""),
                        "startDate": format_ist(info.get("startDate")),
                        "venue": venue_str or "Venue TBA",
                        "team1": {
                            "id": t1.get("teamId"),
                            "name": t1.get("teamName", "Team 1"),
                            "sName": t1.get("teamSName", "T1"),
                            "flag": proxy_flag_path(t1_img),
                            "score": format_innings_score(score.get("team1Score")),
                        },
                        "team2": {
                            "id": t2.get("teamId"),
                            "name": t2.get("teamName", "Team 2"),
                            "sName": t2.get("teamSName", "T2"),
                            "flag": proxy_flag_path(t2_img),
                            "score": format_innings_score(score.get("team2Score")),
                        },
                    }
                )
    return results


def get_matches_feed(tab: str) -> dict:
    tab = tab if tab in ("live", "recent", "upcoming") else "live"
    cache_key = f"matches:{tab}"
    cached = cache_get(cache_key)
    if cached:
        return cached

    url_map = {
        "live": "https://www.cricbuzz.com/cricket-match/live-scores",
        "recent": "https://www.cricbuzz.com/cricket-match/live-scores/recent-matches",
        "upcoming": "https://www.cricbuzz.com/cricket-match/live-scores/upcoming-matches",
    }
    url = url_map[tab]

    try:
        resp = requests.get(url, headers=HTML_HEADERS, timeout=15)
        if resp.status_code != 200:
            return {"matches": [], "error": "Unable to sync live feed right now."}

        page_html = resp.text
        slug_map = {}
        for sm in re.finditer(r'href="/live-cricket-scores/(\d+)/([^"?#/]+)"', page_html):
            slug_map[sm.group(1)] = sm.group(2)

        stream, chunks = parse_rsc_stream(page_html)
        candidates = extract_all_by_key(stream, chunks, "matches")
        for cand in candidates:
            if (
                isinstance(cand, list)
                and cand
                and isinstance(cand[0], dict)
                and "matchType" in cand[0]
                and "seriesMatches" in cand[0]
            ):
                payload = {"matches": parse_page_matches(cand, slug_map), "tab": tab}
                ttl = 10 if tab == "live" else 45
                cache_set(cache_key, payload, ttl=ttl)
                return payload

        return {"matches": [], "error": "No fixtures returned from feed."}
    except Exception:
        return {"matches": [], "error": "Network timeout while fetching fixtures."}


def format_comm_html(item: dict) -> str:
    raw = item.get("commText") or item.get("comm") or ""
    if not raw:
        return ""
    safe_txt = html_lib.escape(str(raw))
    safe_txt = safe_txt.replace("&lt;b&gt;", "<b>").replace("&lt;/b&gt;", "</b>")
    safe_txt = safe_txt.replace("&lt;i&gt;", "<i>").replace("&lt;/i&gt;", "</i>")

    formats = item.get("commentaryFormats") or {}
    if isinstance(formats, dict):
        for fmt_type, fmt_group in formats.items():
            if not isinstance(fmt_group, dict):
                continue
            ids = fmt_group.get("formatId", [])
            vals = fmt_group.get("formatValue", [])
            for fid, fval in zip(ids, vals):
                esc_id = html_lib.escape(str(fid))
                esc_val = html_lib.escape(str(fval))
                if fmt_type == "bold":
                    safe_txt = safe_txt.replace(esc_id, f"<b>{esc_val}</b>")
                else:
                    safe_txt = safe_txt.replace(esc_id, f"<i>{esc_val}</i>")

    safe_txt = re.sub(r"(\\n|\n)+", "<br/>", safe_txt).strip()
    return safe_txt


def parse_mcenter_comm(data: dict) -> tuple[list, dict, str, dict]:
    raw_comm = data.get("matchCommentary") or {}
    if isinstance(raw_comm, dict):
        entries = sorted(
            raw_comm.values(),
            key=lambda x: int(x.get("timestamp", 0)) if isinstance(x, dict) else 0,
            reverse=True,
        )
    elif isinstance(raw_comm, list):
        entries = sorted(
            raw_comm,
            key=lambda x: int(x.get("timestamp", 0)) if isinstance(x, dict) else 0,
            reverse=True,
        )
    else:
        entries = []

    feed = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        ctype = item.get("commType", "commentary")

        if ctype == "over-separator" and isinstance(item.get("overSeparator"), dict):
            sep = item["overSeparator"]
            bat_team = sep.get("batTeamObj") or {}
            striker = sep.get("batStrikerObj") or {}
            non_striker = sep.get("batNonStrikerObj") or {}
            bowler = sep.get("bowlerObj") or {}
            feed.append(
                {
                    "type": "over",
                    "overNumber": sep.get("overNumber", ""),
                    "overSummary": (sep.get("overSummary") or "").strip(),
                    "overRuns": sep.get("overRuns", 0),
                    "teamName": bat_team.get("teamName", ""),
                    "teamScore": bat_team.get("teamScore", ""),
                    "strikerName": striker.get("playerName", ""),
                    "strikerScore": striker.get("playerScore", ""),
                    "nonStrikerName": non_striker.get("playerName", ""),
                    "nonStrikerScore": non_striker.get("playerScore", ""),
                    "bowlerName": bowler.get("playerName", ""),
                    "bowlerScore": bowler.get("playerScore", ""),
                }
            )
            continue

        txt = format_comm_html(item)
        if not txt:
            continue
        ball_val = item.get("ballMetric")
        if ball_val is None:
            ball_val = item.get("overNumber", "")
        ev = item.get("event", [])
        ev_str = ",".join(str(x) for x in ev) if isinstance(ev, list) else str(ev)

        feed.append(
            {
                "type": "ball",
                "ball": str(ball_val) if ball_val != "" else "",
                "event": ev_str,
                "html": txt,
            }
        )

    ms = data.get("miniscore") or {}
    mh = data.get("matchHeader") or {}
    status_str = (ms.get("status") if isinstance(ms, dict) else "") or (
        mh.get("status") if isinstance(mh, dict) else ""
    )

    mini = {}
    if isinstance(ms, dict) and ms:
        bat_t = ms.get("batTeam") or {}
        bat_obj = ms.get("batTeamScoreObj") or {}
        mini = {
            "batTeamId": bat_t.get("teamId") or bat_obj.get("teamId"),
            "teamName": bat_obj.get("teamName", ""),
            "score": bat_t.get("teamScore"),
            "wickets": bat_t.get("teamWkts"),
            "overs": ms.get("overs", ""),
            "crr": ms.get("currentRunRate", ""),
            "rrr": ms.get("requiredRunRate", ""),
            "target": ms.get("target"),
            "striker": dict(ms.get("batsmanStriker") or {}),
            "nonStriker": dict(ms.get("batsmanNonStriker") or {}),
            "bowler1": dict(ms.get("bowlerStriker") or {}),
            "bowler2": dict(ms.get("bowlerNonStriker") or {}),
            "partnership": ms.get("partnerShip") or {},
            "lastWicket": ms.get("lastWicket", ""),
            "recentBalls": ms.get("recentOvsStats", ""),
        }

    header_teams = {}
    if isinstance(mh, dict):
        t1 = mh.get("team1") or {}
        t2 = mh.get("team2") or {}
        if t1 or t2:
            t1_img = extract_image_id(t1)
            t2_img = extract_image_id(t2)
            header_teams = {
                "team1": {
                    "id": t1.get("id") or t1.get("teamId"),
                    "name": t1.get("name") or t1.get("teamName") or "",
                    "sName": t1.get("shortName") or t1.get("teamSName") or "",
                    "flag": proxy_flag_path(t1_img),
                },
                "team2": {
                    "id": t2.get("id") or t2.get("teamId"),
                    "name": t2.get("name") or t2.get("teamName") or "",
                    "sName": t2.get("shortName") or t2.get("teamSName") or "",
                    "flag": proxy_flag_path(t2_img),
                },
            }

    return feed, mini, status_str, header_teams


def iter_values(container):
    if isinstance(container, dict):
        return list(container.values())
    if isinstance(container, list):
        return container
    return []


def normalize_player_list(raw_players, include_staff: bool = False) -> list:
    out = []
    seen = set()
    for p in iter_values(raw_players):
        if not isinstance(p, dict):
            continue
        name = clean_str(p.get("fullName")) or clean_str(p.get("name")) or clean_str(p.get("batName"))
        short_name = clean_str(p.get("name"))
        if not name or name in seen:
            continue
        if not include_staff and p.get("isSupportStaff"):
            continue
        seen.add(name)

        img_id = extract_image_id(p)
        bat_style = clean_str(p.get("battingStyle"))
        bowl_style = clean_str(p.get("bowlingStyle"))
        style_parts = []
        if bat_style:
            style_parts.append(f"{bat_style.title()} Bat")
        if bowl_style:
            style_parts.append(bowl_style)

        out.append(
            {
                "id": p.get("id"),
                "name": name,
                "shortName": short_name or name,
                "photo": proxy_player_path(img_id),
                "role": clean_str(p.get("role")) or clean_str(p.get("playingRole")),
                "style": " • ".join(style_parts),
                "captain": p.get("captain") is True or p.get("isCaptain") is True,
                "keeper": p.get("keeper") is True or p.get("isKeeper") is True,
            }
        )
    return out


def fetch_match_squads(match_id: str, slug: str) -> dict:
    squads = {
        "team1": {"id": None, "name": "", "sName": "", "flag": "", "playingXI": [], "bench": [], "supportStaff": []},
        "team2": {"id": None, "name": "", "sName": "", "flag": "", "playingXI": [], "bench": [], "supportStaff": []},
    }

    sq_url = f"https://www.cricbuzz.com/cricket-match-squads/{match_id}/{slug}"
    try:
        resp = requests.get(sq_url, headers=HTML_HEADERS, timeout=15)
        if resp.status_code != 200:
            return squads

        stream, chunks = parse_rsc_stream(resp.text)

        for tk in ("team1", "team2"):
            for cand in extract_all_by_key(stream, chunks, tk):
                if not isinstance(cand, dict):
                    continue
                players_obj = cand.get("players")
                if not isinstance(players_obj, dict):
                    continue

                team_meta = cand.get("team") if isinstance(cand.get("team"), dict) else cand
                t_img = extract_image_id(team_meta)

                xi_raw = (
                    players_obj.get("playing XI")
                    or players_obj.get("playingXI")
                    or players_obj.get("Squad")
                    or []
                )
                bench_raw = players_obj.get("bench") or players_obj.get("Bench") or []
                staff_raw = players_obj.get("support staff") or players_obj.get("supportStaff") or []

                xi_norm = normalize_player_list(xi_raw)
                bench_norm = normalize_player_list(bench_raw)
                staff_norm = normalize_player_list(staff_raw, include_staff=True)

                if xi_norm or bench_norm:
                    squads[tk] = {
                        "id": team_meta.get("teamId") or team_meta.get("id"),
                        "name": clean_str(team_meta.get("teamName")) or clean_str(team_meta.get("name")),
                        "sName": clean_str(team_meta.get("teamSName")) or clean_str(team_meta.get("shortName")),
                        "flag": proxy_flag_path(t_img),
                        "playingXI": xi_norm,
                        "bench": bench_norm,
                        "supportStaff": staff_norm,
                    }
                    break
    except Exception:
        pass

    return squads


def parse_scorecard_innings(raw_scard: list) -> list:
    innings_list = []
    for idx, sc in enumerate(raw_scard if isinstance(raw_scard, list) else [], start=1):
        if not isinstance(sc, dict):
            continue
        bat_details = sc.get("batTeamDetails") or {}
        bowl_details = sc.get("bowlTeamDetails") or {}
        score_details = sc.get("scoreDetails") or {}
        extras = sc.get("extrasData") or {}

        batsmen = []
        raw_bats = (
            bat_details.get("batsmenData")
            or bat_details.get("batsman")
            or sc.get("batsmenData")
            or []
        )
        for b in iter_values(raw_bats):
            if not isinstance(b, dict) or not b.get("batName"):
                continue
            b_img = extract_image_id(b)
            batsmen.append(
                {
                    "id": b.get("batId") or b.get("id"),
                    "name": b.get("batName", ""),
                    "photo": proxy_player_path(b_img),
                    "outDesc": b.get("outDesc", "not out"),
                    "runs": b.get("runs", 0),
                    "balls": b.get("balls", 0),
                    "fours": b.get("fours", 0),
                    "sixes": b.get("sixes", 0),
                    "sr": b.get("strikeRate", 0),
                }
            )

        bowlers = []
        raw_bowls = (
            bowl_details.get("bowlersData")
            or bowl_details.get("bowler")
            or sc.get("bowlersData")
            or []
        )
        for bw in iter_values(raw_bowls):
            if not isinstance(bw, dict) or not bw.get("bowlName"):
                continue
            bw_img = extract_image_id(bw)
            bowlers.append(
                {
                    "id": bw.get("bowlId") or bw.get("id"),
                    "name": bw.get("bowlName", ""),
                    "photo": proxy_player_path(bw_img),
                    "overs": bw.get("overs", 0),
                    "maidens": bw.get("maidens", 0),
                    "runs": bw.get("runs", 0),
                    "wickets": bw.get("wickets", 0),
                    "eco": bw.get("economy", 0),
                }
            )

        fow = []
        raw_fow = sc.get("wicketsData") or sc.get("fow") or []
        for w in iter_values(raw_fow):
            if isinstance(w, dict) and w.get("batName"):
                fow.append(
                    f"{w.get('wktRuns')}/{w.get('wktNbr')} ({w.get('batName')}, {w.get('wktOver')} ov)"
                )

        innings_list.append(
            {
                "inningsId": sc.get("inningsId") or idx,
                "batTeamId": bat_details.get("batTeamId"),
                "teamName": bat_details.get("batTeamName") or sc.get("batTeamName") or f"Innings {idx}",
                "teamSName": bat_details.get("batTeamShortName") or "",
                "bowlTeamId": bowl_details.get("bowlTeamId"),
                "bowlTeamName": bowl_details.get("bowlTeamName") or "",
                "runs": score_details.get("runs", 0),
                "wickets": score_details.get("wickets", 0),
                "overs": score_details.get("overs", 0),
                "runRate": score_details.get("runRate", 0),
                "extras": (
                    f"{extras.get('total', 0)} "
                    f"(b {extras.get('byes', 0)}, lb {extras.get('legByes', 0)}, "
                    f"w {extras.get('wides', 0)}, nb {extras.get('noBalls', 0)})"
                ),
                "batsmen": batsmen,
                "bowlers": bowlers,
                "fow": fow,
            }
        )
    return innings_list


def get_match_center(match_id: str, slug: str = "match") -> dict:
    if not str(match_id).isdigit():
        return {"error": "Invalid match identifier"}

    slug = re.sub(r"[^a-zA-Z0-9\-]", "", slug) or "match"
    cache_key = f"match:{match_id}:{slug}"
    cached = cache_get(cache_key)
    if cached:
        return cached

    req_headers = {
        **API_HEADERS,
        "Referer": f"https://www.cricbuzz.com/live-cricket-scores/{match_id}/{slug}",
    }

    comm_feed = []
    miniscore = {}
    status_str = ""
    header_teams = {}
    try:
        r_comm = requests.get(
            f"https://www.cricbuzz.com/api/mcenter/comm/{match_id}",
            headers=req_headers,
            timeout=15,
        )
        if r_comm.status_code == 200:
            comm_feed, miniscore, status_str, header_teams = parse_mcenter_comm(r_comm.json())
    except Exception:
        pass

    innings_list = []
    for sc_api in (
        f"https://www.cricbuzz.com/api/mcenter/hscard/{match_id}",
        f"https://www.cricbuzz.com/api/mcenter/scard/{match_id}",
    ):
        try:
            r_sc = requests.get(sc_api, headers=req_headers, timeout=12)
            if r_sc.status_code == 200:
                sc_json = r_sc.json()
                raw_sc = sc_json.get("scoreCard") or sc_json.get("scorecard") or []
                innings_list = parse_scorecard_innings(raw_sc)
                if innings_list:
                    break
        except Exception:
            continue

    if not innings_list:
        try:
            scard_url = f"https://www.cricbuzz.com/live-cricket-scorecard/{match_id}/{slug}"
            r2 = requests.get(scard_url, headers=HTML_HEADERS, timeout=15)
            if r2.status_code == 200:
                s_stream, s_chunks = parse_rsc_stream(r2.text)
                for key in ("scoreCard", "scorecard"):
                    for cand in extract_all_by_key(s_stream, s_chunks, key):
                        if isinstance(cand, list) and cand:
                            innings_list = parse_scorecard_innings(cand)
                            if innings_list:
                                break
                    if innings_list:
                        break
        except Exception:
            pass

    # Cache squads longer (5 min) since Playing XI rarely changes mid-innings
    sq_cache_key = f"squads:{match_id}:{slug}"
    squads = cache_get(sq_cache_key)
    if not squads:
        squads = fetch_match_squads(match_id, slug)
        if squads.get("team1", {}).get("playingXI") or squads.get("team2", {}).get("playingXI"):
            cache_set(sq_cache_key, squads, ttl=300)

    photo_by_id = {}
    photo_by_name = {}
    for tk in ("team1", "team2"):
        t_sq = squads.get(tk) or {}
        for grp in ("playingXI", "bench", "supportStaff"):
            for p in t_sq.get(grp) or []:
                p_url = p.get("photo", "")
                if not p_url:
                    continue
                if p.get("id") is not None:
                    photo_by_id[str(p["id"])] = p_url
                if p.get("name"):
                    photo_by_name[p["name"].lower().strip()] = p_url
                if p.get("shortName"):
                    photo_by_name[p["shortName"].lower().strip()] = p_url

    def lookup_photo(pid, pname) -> str:
        if pid is not None and str(pid) in photo_by_id:
            return photo_by_id[str(pid)]
        if pname:
            return photo_by_name.get(str(pname).lower().strip(), "")
        return ""

    for inn in innings_list:
        for b in inn.get("batsmen") or []:
            if not b.get("photo"):
                b["photo"] = lookup_photo(b.get("id"), b.get("name"))
        for bw in inn.get("bowlers") or []:
            if not bw.get("photo"):
                bw["photo"] = lookup_photo(bw.get("id"), bw.get("name"))

    if miniscore:
        for key in ("striker", "nonStriker", "bowler1", "bowler2"):
            obj = miniscore.get(key)
            if isinstance(obj, dict) and obj.get("name"):
                obj["photo"] = lookup_photo(obj.get("id"), obj.get("name"))

    payload = {
        "status": status_str,
        "miniscore": miniscore,
        "teams": header_teams,
        "squads": squads,
        "innings": innings_list,
        "commentary": comm_feed,
    }
    cache_set(cache_key, payload, ttl=10)
    return payload

"""热歌榜单：各平台排行榜（热歌 / 新歌 / 飙升 …）的拉取、下载与推送。

设计要点
--------
- 展示：每个平台能拉到哪些榜单就展示哪些（list_charts 动态枚举）。
- 选择：用户**按榜单「类型」勾选**（热歌榜 / 新歌榜 / 飙升榜 …），而不是按平台。
  ``display_name`` 会把「云音乐新歌榜」「巅峰榜·新歌榜」这类平台前缀剥掉，归一成
  统一的类型名，方便跨平台统一勾选。空列表 = 推送全部类型。
- 推送：每个被选中的榜单 → 写出一张歌单，命名
  ``<图标>[<类型>]<平台名>-<月日>``（如 ``🎵[新歌榜]网易云-11月7日``）。
  每天夜间 12 点（调度器 cron）或手动触发时刷新；命名带日期，每天是一份独立快照，
  同步时会删掉同一榜单之前日期的旧快照，只保留当天这一份。
- 下载+刮削：榜单曲目**不限于本地曲库**——缺的歌会走 resolver 多音源下载并刮削
  （封面/歌词/元数据），落进音乐库后由 Navidrome/飞牛扫描入库，再写进歌单。
  因此「榜单歌单」=「这张榜 Top N 里你已拥有 + 自动补齐下载的部分」。
- 队列：sync_charts 内部用互斥锁 + 待补跑标志，手动触发与定时任务若重叠，
  后者不会丢失，会在本轮结束后自动补跑一次（合并触发，不会重复跑两遍）。
- KW / 咪咕 官方接口需要签名校验，游客直连拿不到，只展示、不拉取、不可勾选。
  其余三家（网易云 / QQ / 酷狗）已实测可用。
"""
import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

from . import platforms, resolver, scraper, writers
from .core import kv_get, kv_set, log_api, merged_targets, now
from .platforms import PlatformError

# 平台展示元信息。supported=False 的平台只展示、不拉取、不可勾选推送。
CHART_PLATFORMS = {
    "wy": {"name": "网易云", "icon": "🎵", "supported": True},
    "tx": {"name": "QQ音乐", "icon": "🐧", "supported": True},
    "kg": {"name": "酷狗", "icon": "🐶", "supported": True},
    "kw": {"name": "酷我", "icon": "🎧", "supported": False,
           "reason": "官方接口需签名校验，游客直连拿不到，暂未接入"},
    "mg": {"name": "咪咕", "icon": "🎶", "supported": False,
           "reason": "官方接口需签名校验，游客直连拿不到，暂未接入"},
}

DEFAULT_TOP_N = 30
DEFAULT_TARGETS = ["navidrome"]
DEFAULT_CHART_TYPES = ["热歌榜", "新歌榜", "飙升榜"]
DEFAULT_DOWNLOAD_MISSING = True
DEFAULT_MAX_DOWNLOADS = 800   # 单次同步最多新下载多少首（防失控；本地已有的不计入）

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126 Safari/537.36")
_WY_HDR = {"User-Agent": _UA, "Referer": "https://music.163.com/"}
_TX_HDR = {"User-Agent": _UA, "Referer": "https://y.qq.com/", "Origin": "https://y.qq.com"}
_KG_HDR = {"User-Agent": _UA}
_TIMEOUT = 20

# 榜单名里常见的平台前缀，剥掉后归一成统一的「类型」名。
# 按长度降序排，保证「网易云音乐飙升榜」先命中「网易云音乐」而不是「网易云」。
_PREFIXES = sorted(
    ["网易云音乐", "云音乐·", "云音乐", "QQ音乐", "酷狗音乐",
     "音乐馆", "巅峰榜·", "巅峰榜", "网易云", "酷狗"],
    key=len, reverse=True)

# 简单的内存缓存：榜单列表 6h、榜单曲目 30min、可选类型 6h。
_cache = {}
_cache_lock = threading.Lock()

# 同步互斥：手动触发与定时任务共用一把锁，防止两轮重叠把目标端写爆。
_sync_lock = threading.Lock()
# 待补跑标志：本轮进行中又来触发时置位，本轮结束时据此再跑一次（不漏更新）。
_sync_pending = False
_pending_lock = threading.Lock()


def _cget(key, ttl):
    with _cache_lock:
        v = _cache.get(key)
        if v and time.time() - v[0] < ttl:
            return v[1]
    return None


def _cset(key, val):
    with _cache_lock:
        _cache[key] = (time.time(), val)


# ───────────────────────────── 类型名归一化

def display_name(name):
    """把平台榜单名剥掉前缀，归一成统一的类型名。

    例：``云音乐新歌榜`` → ``新歌榜``；``巅峰榜·飙升榜`` → ``飙升榜``；
    ``云音乐欧美新歌榜`` → ``欧美新歌榜``。
    """
    n = (name or "").strip()
    for p in _PREFIXES:
        if n.startswith(p):
            n = n[len(p):].strip()
            break
    return n or name


def _date_str():
    """当天日期串，如 ``11月7日``，用于歌单名。"""
    d = datetime.now()
    return f"{d.month}月{d.day}日"


# ───────────────────────────── 各平台：榜单列表

def _wy_list():
    r = requests.get("https://music.163.com/api/toplist/", headers=_WY_HDR, timeout=_TIMEOUT)
    d = r.json()
    out = []
    for it in (d.get("list") or []):
        cid = it.get("id")
        name = it.get("name") or it.get("englishTitle")
        if not cid or not name:
            continue
        # 接口里官方榜单（飙升/新歌/热歌/古典/电音/说唱…）都带 id+name，
        # 直接全量保留——用户要求「只要有的榜单都展示」。
        out.append({
            "id": str(cid),
            "name": name,
            "cover": it.get("coverImgUrl") or "",
            "update": it.get("updateFrequency") or "",
        })
    if not out:
        raise PlatformError("网易云榜单列表为空（接口可能改版）")
    return out


def _tx_list():
    url = ("https://c.y.qq.com/v8/fcg-bin/fcg_v8_toplist_opt.fcg"
           "?page=index&format=html&tpl=macv4&v8debug=1")
    r = requests.get(url, headers=_TX_HDR, timeout=_TIMEOUT)
    # 响应用 jsonCallback([{GroupName, List:[...]}, ...]) 包成数组，
    # 不再是旧版的 {data:{topList}} 对象结构。
    m = re.search(r"jsonCallback\((.*)\)\s*;?\s*$", r.text, re.S)
    if not m:
        raise PlatformError("QQ 榜单列表解析失败（页面结构变化）")
    try:
        groups = json.loads(m.group(1))
    except ValueError:
        raise PlatformError("QQ 榜单列表 JSON 解析失败")
    if not isinstance(groups, list):
        raise PlatformError("QQ 榜单列表结构异常")
    out = []
    for g in groups:
        for it in (g.get("List") or []):
            cid = it.get("topID")
            name = it.get("ListName")
            if not cid or not name:
                continue
            out.append({
                "id": str(cid),
                "name": name,
                "cover": it.get("pic") or it.get("MacListPicUrl") or "",
                "update": it.get("update_key") or "",
            })
    if not out:
        raise PlatformError("QQ 榜单列表为空（接口可能改版）")
    return out


def _kg_list():
    d = requests.get("https://m.kugou.com/rank/list&json=true",
                    headers=_KG_HDR, timeout=_TIMEOUT).json()
    rl = (d.get("rank") or {}).get("list") or []
    out = [{"id": str(it["rankid"]), "name": it.get("rankname", ""), "cover": "", "update": ""}
           for it in rl if it.get("rankid")]
    if not out:
        raise PlatformError("酷狗榜单列表为空")
    return out


_LISTERS = {"wy": _wy_list, "tx": _tx_list, "kg": _kg_list}


# ───────────────────────────── 各平台：榜单曲目

def _wy_tracks(chart_id, top_n):
    d = platforms.detail("wy", chart_id)
    return [{"title": t.get("title", ""), "artist": t.get("artist", "")}
            for t in (d.get("tracks") or [])[:top_n]]


def _tx_tracks(chart_id, top_n):
    payload = {"detail": {"module": "musicToplist.ToplistInfoServer", "method": "GetDetail",
                "param": {"topId": int(chart_id), "offset": 0, "num": top_n}}}
    params = {"-": "getUCGI", "g_tk": 5381, "loginUin": 0, "hostUin": 0,
              "format": "json", "inCharset": "utf8", "outCharset": "utf-8", "notice": 0,
              "platform": "yqq.json", "needNewCode": 0,
              "data": json.dumps(payload, separators=(",", ":"))}
    r = requests.get("https://u.y.qq.com/cgi-bin/musicu.fcg?" + urllib.parse.urlencode(params),
                     headers=_TX_HDR, timeout=_TIMEOUT)
    det = (r.json().get("detail") or {}).get("data") or {}
    sl = det.get("songInfoList") or det.get("list") or []
    out = []
    for s in sl[:top_n]:
        title = s.get("title") or s.get("name") or s.get("songName")
        singers = "/".join(a.get("name", "") for a in (s.get("singer") or []) if a.get("name"))
        if title:
            out.append({"title": title, "artist": singers})
    return out


def _kg_tracks(chart_id, top_n):
    d = requests.get(f"https://m.kugou.com/rank/info/?rankid={chart_id}&page=1&json=true",
                     headers=_KG_HDR, timeout=_TIMEOUT).json()
    songs = d.get("songs") or []
    if isinstance(songs, dict):
        # 部分榜单（如飙升榜 rankid=6666）songs 是对象 {total,page,list:[...]}，
        # 直接 songs[:top_n] 会变成 dict[slice] → KeyError: slice(None, 5, None)。
        songs = songs.get("list") or []
    out = []
    for s in songs[:top_n]:
        title = s.get("songname") or s.get("filename")
        authors = s.get("authors") or []
        artist = "/".join(a.get("author_name", "") for a in authors if a.get("author_name"))
        artist = artist or s.get("singername") or ""
        if title:
            out.append({"title": title, "artist": artist})
    return out


_TRACKERS = {"wy": _wy_tracks, "tx": _tx_tracks, "kg": _kg_tracks}


# ───────────────────────────── 对外接口

def list_charts(platform):
    """返回某平台所有可拉取的榜单 [{id,name,cover,update}]。"""
    meta = CHART_PLATFORMS.get(platform)
    if not meta or not meta["supported"]:
        raise PlatformError(f"{meta['name'] if meta else platform} 榜单接口暂不可用")
    key = f"list:{platform}"
    cached = _cget(key, 6 * 3600)
    if cached is not None:
        return cached
    charts = _LISTERS[platform]()
    _cset(key, charts)
    return charts


def fetch_chart(platform, chart_id, top_n=DEFAULT_TOP_N):
    """返回某榜单前 top_n 首 [{title,artist}]。"""
    key = f"tracks:{platform}:{chart_id}:{top_n}"
    cached = _cget(key, 30 * 60)
    if cached is not None:
        return cached
    tracks = _TRACKERS[platform](chart_id, top_n)
    _cset(key, tracks)
    return tracks


def available_types():
    """跨平台枚举所有榜单类型（剥前缀后的名字），去重并标注覆盖的平台。

    用于前端「按类型勾选」的多选框；缓存 6h（底层 list_charts 也已缓存）。
    """
    key = "types"
    cached = _cget(key, 6 * 3600)
    if cached is not None:
        return cached
    m = {}
    for plat in ("wy", "tx", "kg"):
        try:
            for c in list_charts(plat):
                t = display_name(c["name"])
                entry = m.setdefault(t, {"name": t, "platforms": set()})
                entry["platforms"].add(plat)
        except Exception as e:
            log_api.warning("热歌榜单枚举类型失败（%s）：%s", plat, e)
    out = [{"name": t, "platforms": sorted(v["platforms"])} for t, v in m.items()]
    out.sort(key=lambda x: x["name"])
    _cset(key, out)
    return out


def playlist_name(platform, chart_display, date_str):
    m = CHART_PLATFORMS[platform]
    return f"{m['icon']}[{chart_display}]{m['name']}-{date_str}"


# ───────────────────────────── 配置（kv: chart_push）

def get_config():
    cfg = kv_get("chart_push") or {}
    targets = cfg.get("targets")
    if targets is None:
        targets = [t for t, m in merged_targets().items() if m.get("enabled")] or list(DEFAULT_TARGETS)
    chart_types = cfg.get("chart_types")
    if chart_types is None:
        chart_types = list(DEFAULT_CHART_TYPES)
    return {
        "targets": targets,
        "chart_types": chart_types,
        "top_n": int(cfg.get("top_n", DEFAULT_TOP_N)),
        "download_missing": bool(cfg.get("download_missing", DEFAULT_DOWNLOAD_MISSING)),
        "max_downloads": int(cfg.get("max_downloads", DEFAULT_MAX_DOWNLOADS)),
    }


def set_config(body):
    body = body or {}
    cfg = {
        "targets": [t for t in (body.get("targets") or []) if merged_targets().get(t)],
        "chart_types": [str(x) for x in (body.get("chart_types") or [])],
        "top_n": max(1, min(100, int(body.get("top_n", DEFAULT_TOP_N) or DEFAULT_TOP_N))),
        "download_missing": bool(body.get("download_missing", DEFAULT_DOWNLOAD_MISSING)),
        "max_downloads": max(0, min(5000, int(body.get("max_downloads", DEFAULT_MAX_DOWNLOADS)
                                       or DEFAULT_MAX_DOWNLOADS))),
    }
    kv_set("chart_push", cfg)
    return cfg


def get_status():
    return kv_get("chart_push_status") or {}


def _set_status(**kw):
    st = {"updated_at": now()}
    st.update(kw)
    kv_set("chart_push_status", st)


# ───────────────────────────── 实时进度（内存态，任务中心轮询展示）

# 同步进行中的实时进度；任务中心「热歌榜单同步」卡片每几秒 GET 一次。
# last 字段放最近一轮的落盘结果（kv chart_push_status），空闲时卡片展示它。
_progress = {
    "running": False,
    "phase": "idle",          # idle / plan / resolve / scan / write / done / error
    "phase_label": "空闲",
    "current": "",            # 正在处理的榜单歌单名
    "charts_done": 0,
    "charts_total": 0,
    "local": 0,
    "downloaded": 0,
    "skipped": 0,
    "started_at": "",
    "updated_at": "",
    "error": "",
    "last": None,             # 最近一轮结果 = get_status()，缓存一份省一次 KV 读
}
_prog_lock = threading.Lock()


def _prog(**kw):
    with _prog_lock:
        _progress.update(kw)
        _progress["updated_at"] = now()


def get_progress():
    """同步实时进度快照（含最近一轮结果），供 /api/charts/progress。"""
    with _prog_lock:
        snap = dict(_progress)
    snap["last"] = get_status()
    return snap


# ───────────────────────────── 同步（调度器 / 手动触发）

def _resolve_tracks(platform, chart_id, top_n, allow_dl, budget, counters):
    """取榜单曲目并解析：缺歌时（allow_dl 且预算内）走 resolver 下载+刮削，
    否则仅本地匹配。返回 (pairs, files)：pairs=[(title,artist)]，files=[path]。
    """
    tracks = fetch_chart(platform, chart_id, top_n)
    dl = [0]  # 已新下载计数（可变包装）

    def work(t):
        title, artist = t["title"], t["artist"]
        if allow_dl and dl[0] < budget:
            try:
                r = resolver.resolve_track(title, artist)
            except Exception:
                counters["skipped"] = counters.get("skipped", 0) + 1
                return None
            counters[r["status"]] = counters.get(r["status"], 0) + 1
            if r["status"] == "downloaded":
                dl[0] += 1
                # 下载成功立刻刮削（补专辑/流派/年份/封面/歌词，写正标题歌手标签），
                # 与流水线 _resolve_one 一致。不刮削的话文件里是音源的原始标签，
                # Navidrome 扫库后按榜单歌名 search3 会完全匹配不上。
                try:
                    detail = scraper.scrape(r["path"], r.get("meta") or {})
                    resolver.write_scrape_tags(r["path"], detail.get("meta") or {})
                except Exception as scrape_err:
                    log_api.warning("热歌榜单刮削失败 %s - %s：%s",
                                    title, artist, str(scrape_err)[:120])
            if r["status"] == "skipped":
                return None
            return (title, artist), r.get("path")
        # 仅本地匹配：不下载
        try:
            hit = resolver.local_match(title, artist)
        except Exception:
            hit = None
        if hit:
            counters["local"] = counters.get("local", 0) + 1
            return (title, artist), hit
        counters["skipped"] = counters.get("skipped", 0) + 1
        return None

    pairs, files = [], []
    with ThreadPoolExecutor(max_workers=3) as ex:
        for res in ex.map(work, tracks):
            if res is None:
                continue
            p, path = res
            pairs.append(p)
            if path:
                files.append(path)
    return pairs, files


def _cleanup_old_dated(writers_list, date_str):
    """同一榜单只保留当天这一份：删掉名字形如 icon[类型]平台-月日 且日期≠今天的旧歌单。"""
    for w in writers_list:
        lp = getattr(w, "list_playlists", None)
        dp = getattr(w, "delete_playlist", None)
        if not (callable(lp) and callable(dp)):
            continue
        try:
            pls = lp()
        except Exception as e:
            log_api.warning("热歌榜单清理：读取 %s 歌单列表失败：%s", getattr(w, "name", "?"), e)
            continue
        for p in pls:
            nm = p.get("name") or ""
            for plat, m in CHART_PLATFORMS.items():
                if not m["supported"]:
                    continue
                pat = (re.escape(f"{m['icon']}[") + r"(?P<chart>.+?)"
                       + re.escape(f"]{m['name']}-") + r"(?P<date>\d+月\d+日)$")
                mm = re.match(pat, nm)
                if mm and mm.group("date") != date_str:
                    try:
                        dp(p["id"])
                        log_api.info("热歌榜单清理：删除旧快照 %s", nm)
                    except Exception as e:
                        log_api.warning("热歌榜单清理：删除 %s 失败：%s", nm, e)


def sync_charts():
    """后台执行的同步入口。

    用互斥锁保证同时只有一轮在跑；若本轮进行中又来触发（手动/定时重叠），
    置位 ``_sync_pending``，本轮结束后再补跑一次 —— 不会漏掉任何一次更新。
    """
    if not _sync_lock.acquire(blocking=False):
        with _pending_lock:
            _sync_pending = True
        log_api.info("热歌榜单同步：上一轮未结束，已记入待补跑队列")
        return
    try:
        while True:
            with _pending_lock:
                _sync_pending = False
            try:
                _sync_charts_locked()
            except Exception as e:
                log_api.exception("热歌榜单同步异常")
                _prog(running=False, phase="error", phase_label="同步异常",
                      current="", error=str(e)[:200])
                _set_status(errors=[f"同步异常：{str(e)[:200]}"])
            with _pending_lock:
                if not _sync_pending:
                    break
    finally:
        _sync_lock.release()


def _sync_charts_locked():
    """实际同步逻辑：收集榜单 → 解析曲目（含下载）→ 触发扫描 → 多目标写歌单
    → 清理旧快照。全程更新 ``_progress`` 供任务中心实时展示。"""
    cfg = get_config()
    _prog(running=True, phase="plan", phase_label="正在读取榜单列表", current="",
          charts_done=0, charts_total=0, local=0, downloaded=0, skipped=0,
          started_at=now(), error="")

    targets_cfg = merged_targets()
    writers_list = writers.build_writers(targets_cfg, wanted=cfg["targets"])
    if not writers_list:
        _prog(running=False, phase="error", phase_label="无法同步", error="未配置任何可用推送目标")
        _set_status(skipped="未配置任何可用推送目标（navidrome/feiniu）")
        return

    date_str = _date_str()
    selected = set(cfg["chart_types"])
    push_all = (len(selected) == 0)   # 空 = 推送全部类型

    # 1) 收集所有要推送的榜单（先全量枚举，得到总数，进度条才有分母）
    todo = []          # (platform, chart_display, chart_id, name)
    errors = []
    for plat in ("wy", "tx", "kg"):
        try:
            charts = list_charts(plat)
        except Exception as e:
            errors.append(f"{CHART_PLATFORMS[plat]['name']} 榜单列表失败：{e}")
            continue
        for ch in charts:
            disp = display_name(ch["name"])
            if not push_all and disp not in selected:
                continue
            todo.append((plat, disp, ch["id"], playlist_name(plat, disp, date_str)))
    _prog(charts_total=len(todo), phase="resolve", phase_label="解析榜单曲目（缺歌自动下载）")

    # 2) 逐榜解析曲目（缺歌则下载+刮削）
    plan = []          # (platform, chart_display, name, pairs, files)
    counters = {"local": 0, "downloaded": 0, "skipped": 0}
    for i, (plat, disp, cid, name) in enumerate(todo):
        _prog(current=name, charts_done=i)
        try:
            pairs, files = _resolve_tracks(
                plat, cid, cfg["top_n"],
                cfg["download_missing"], cfg["max_downloads"], counters)
        except Exception as e:
            errors.append(f"{name}：解析失败 {str(e)[:120]}")
            continue
        _prog(local=counters.get("local", 0), downloaded=counters.get("downloaded", 0),
              skipped=counters.get("skipped", 0))
        if not pairs:
            errors.append(f"{name}：无可用曲目（曲库无匹配且未下载成功）")
            continue
        plan.append((plat, disp, name, pairs, files))
    _prog(charts_done=len(todo), current="")

    if not plan:
        _prog(running=False, phase="done", phase_label="同步完成（本轮无可写入的榜单）",
              current="", error="")
        _set_status(ok=0, total=0, errors=errors[:20],
                    local=counters.get("local", 0),
                    downloaded=counters.get("downloaded", 0),
                    skipped=counters.get("skipped", 0))
        return

    # 3) 触发 Navidrome 扫描，让新下载的歌入库（飞牛自带 wait_visible 会在写时等待）
    _prog(phase="scan", phase_label="等待音乐库扫描入库（新下载的歌）", current="")
    for w in writers_list:
        if hasattr(w, "start_scan"):
            try:
                w.start_scan()
                if hasattr(w, "wait_scan_done"):
                    w.wait_scan_done(timeout=600)
                else:
                    w.wait_scan(timeout=600)
            except Exception as e:
                log_api.warning("热歌榜单同步：%s 触发扫描失败：%s",
                                getattr(w, "name", "?"), e)

    # 4) 写歌单（每个目标各写一份，同名歌单 upsert 覆盖）。
    #    Navidrome 端若报「0 首定位到」多为扫描入库滞后，阶梯重试兜底
    #    （大库首轮扫描可能要几分钟，45s 固定间隔不够）。
    _prog(phase="write", phase_label="写入榜单歌单", current="")
    total, ok = 0, 0
    for w in writers_list:
        is_nav = (getattr(w, "name", "") == "navidrome")
        for (plat, disp, name, pairs, files) in plan:
            total += 1
            _prog(current=name)
            # 阶梯等待：20s / 30s / 45s / 60s，累计约 2.5 分钟
            waits = [20, 30, 45, 60] if is_nav else []
            for attempt in range(len(waits) + 1):
                try:
                    w.upsert(name, pairs, [] if is_nav else files)
                    ok += 1
                    break
                except Exception as e:
                    msg = str(e)
                    if attempt < len(waits) and ("定位" in msg or "扫描" in msg):
                        log_api.info("热歌榜单：%s 尚未入库，%ss 后重试（%s/%s）",
                                     name, waits[attempt], attempt + 1, len(waits))
                        time.sleep(waits[attempt])
                        continue
                    errors.append(f"{name}：{msg[:160]}")
                    break

    # 5) 清理：同一榜单只保留当天这一份
    _prog(phase="cleanup", phase_label="清理旧日期快照", current="")
    _cleanup_old_dated(writers_list, date_str)

    _prog(running=False, phase="done", phase_label="同步完成", current="", error="")
    _set_status(ok=ok, total=total, errors=errors[:20],
                local=counters.get("local", 0),
                downloaded=counters.get("downloaded", 0),
                skipped=counters.get("skipped", 0))
    log_api.info("热歌榜单同步完成：%s/%s 张歌单写入（目标 %s），本地命中 %s / 新下载 %s / 跳过 %s",
                 ok, total, ",".join(cfg["targets"]),
                 counters.get("local", 0), counters.get("downloaded", 0),
                 counters.get("skipped", 0))

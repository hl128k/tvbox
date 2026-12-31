import concurrent.futures
import copy
import json
import re
import threading
import time
from collections import Counter
from urllib.parse import urljoin, urlparse

import json5
import requests
from requests.adapters import HTTPAdapter
import urllib3

ASSET_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}
GITHUB_URL_RAW_RE = re.compile(
    r"""^https://github\.com/([^/\s]+/[^/\s]+)/raw/(?:refs/heads/)?(.+)$"""
)
RAW_URL_GHUSER_RE = re.compile(
    r"""^https://raw\.githubusercontent\.com/([^/\s]+/[^/\s]+)/+(?:refs/heads/)?(.+)$"""
)
SCRIPT_EXTS = (".jar", ".json", ".js", ".py", ".txt")
CMS_MARKERS = ("{", "<rss", "<list", "<video", '"list"', '"class"')

DEFAULT_RULES = {
    "blacklist_name_keywords": [],
    "blacklist_keys": [],
    "blacklist_apis": [],
    "whitelist_name_keywords": [],
    "keep_single_apis": [],
    "source_priority": [],
    "max_sites": 120,
    "validate_cms": True,
    "validate_lives": True,
    "max_lives": 20,
    "max_parses": 20,
}


def load_rules(rules_path="./clean_rules.json"):
    rules = copy.deepcopy(DEFAULT_RULES)
    try:
        with open(rules_path, "r", encoding="utf-8") as fp:
            loaded = json.load(fp)
        if isinstance(loaded, dict):
            rules.update(loaded)
    except Exception as e:
        print(f"[CLEAN-WARN] 读取规则文件失败 ({rules_path})，使用默认空规则 -> {type(e).__name__}: {e}")
    return rules


def parse_config_text(name, text):
    if not isinstance(text, str):
        print(f"[CLEAN-SKIP] {name}: 内容非字符串")
        return None
    cleaned = text.lstrip("\ufeff \t\r\n")
    if not cleaned:
        print(f"[CLEAN-SKIP] {name}: 内容为空")
        return None
    obj = None
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError as e1:
        try:
            obj = json5.loads(cleaned)
        except Exception as e2:
            print(f"[CLEAN-SKIP] {name}: 解析失败 (json: {e1}; json5: {e2})")
            return None
    except Exception as e1:
        print(f"[CLEAN-SKIP] {name}: 解析异常 -> {type(e1).__name__}: {e1}")
        return None

    if not isinstance(obj, dict):
        print(f"[CLEAN-INFO] {name}: 顶层非 JSON 对象，跳过")
        return None
    sites = obj.get("sites")
    if not isinstance(sites, list) or len(sites) == 0:
        print(f"[CLEAN-INFO] {name}: 非单仓配置（无 sites），跳过")
        return None
    return obj


def _to_github_raw_suffix(url):
    m = GITHUB_URL_RAW_RE.match(url) or RAW_URL_GHUSER_RE.match(url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def canonical_url(url):
    if not isinstance(url, str):
        return ""
    u = url.strip().split(";")[0].strip()
    suffix = _to_github_raw_suffix(u)
    if suffix:
        return f"gh://{suffix}"
    return u


def _is_localhost_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0") or host.startswith("127.")


def resolve_relative_str(s, base_path):
    if not isinstance(s, str) or not base_path:
        return s
    stripped = s.strip()
    if stripped.startswith("./") or stripped.startswith("../"):
        parts = stripped.split(";", 1)
        head = urljoin(base_path, parts[0])
        return f"{head};{parts[1]}" if len(parts) > 1 else head
    return s


def resolve_relative_value(val, base_path):
    if isinstance(val, str):
        return resolve_relative_str(val, base_path)
    if isinstance(val, list):
        return [resolve_relative_value(v, base_path) for v in val]
    if isinstance(val, dict):
        return {k: resolve_relative_value(v, base_path) for k, v in val.items()}
    return val


def _normalize_site_type(raw_type):
    if isinstance(raw_type, int):
        return raw_type
    if isinstance(raw_type, str):
        s = raw_type.strip()
        if s.isdigit():
            return int(s)
    return raw_type


def _canonical_ext_str(ext):
    if ext is None:
        return ""
    if isinstance(ext, str):
        return canonical_url(ext) if ext.strip().startswith("http") else ext.strip()
    try:
        return json.dumps(ext, ensure_ascii=False, sort_keys=True)
    except Exception:
        return str(ext)


def _extract_http_ext_url(ext):
    if not isinstance(ext, str):
        return None
    s = ext.strip()
    if not s.startswith("http"):
        return None
    if any(ch.isspace() for ch in s) or "$" in s:
        return None
    base = s.split(";", 1)[0].strip()
    if not base.startswith("http") or _is_localhost_url(base):
        return None
    return base


def _matches_blacklist(site, bl_names, bl_keys, bl_apis):
    name = str(site.get("name") or "").strip()
    key = str(site.get("key") or "").strip()
    api = str(site.get("api") or "").strip()
    jar = str(site.get("jar") or "").strip()
    ext = site.get("ext")
    if not name or not api:
        return True
    name_l = name.lower()
    for kw in bl_names:
        if kw and kw in name_l:
            return True
    if key.lower() in bl_keys:
        return True
    ext_l = ext.lower() if isinstance(ext, str) else ""
    api_l = api.lower()
    jar_l = jar.lower()
    for pat in bl_apis:
        if pat and (pat in api_l or pat in jar_l or pat in ext_l):
            return True
    return False


def _matches_whitelist(site, wl_names):
    name_l = str(site.get("name") or "").lower()
    return any(kw and kw in name_l for kw in wl_names)


def _looks_like_html(chunk_bytes):
    head = chunk_bytes.lstrip()[:32].lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


def _url_is_text_or_jar_asset(url):
    path_l = urlparse(url).path.lower()
    return any(path_l.endswith(ext) for ext in SCRIPT_EXTS)


class _Prober:
    def __init__(self, fallback_mirrors=None, direct_github_failed=False):
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.fallback_mirrors = list(fallback_mirrors or [])
        self._gh_failures = 2 if direct_github_failed else 0
        self._lock = threading.Lock()

    def close(self):
        self.session.close()

    def _candidate_urls(self, url):
        gh_suffix = _to_github_raw_suffix(url)
        if not gh_suffix or not self.fallback_mirrors:
            return [(url, False)]
        with self._lock:
            use_fallback_first = self._gh_failures >= 2
        fallbacks = [(f"{m}/{gh_suffix}", True) for m in self.fallback_mirrors]
        if use_fallback_first:
            return fallbacks
        return [(url, False)] + fallbacks

    def _record_direct_result(self, succeeded):
        with self._lock:
            if succeeded:
                self._gh_failures = 0
            else:
                self._gh_failures += 1

    def _head_or_range_get(self, url):
        is_asset = _url_is_text_or_jar_asset(url)
        try:
            r = self.session.head(
                url,
                headers=ASSET_HEADERS,
                allow_redirects=True,
                timeout=(4, 10),
                verify=False,
            )
            status = r.status_code
            content_len = r.headers.get("Content-Length")
            r.close()
            if 200 <= status < 400 and content_len != "0":
                return True, False
            if status not in (400, 403, 405, 501) and content_len != "0":
                return False, False
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            return False, True
        except Exception:
            return False, False

        # Fallback: Range GET (read at most 128 bytes)
        r = None
        try:
            get_headers = dict(ASSET_HEADERS)
            get_headers["Range"] = "bytes=0-64"
            r = self.session.get(
                url,
                headers=get_headers,
                allow_redirects=True,
                stream=True,
                timeout=(4, 10),
                verify=False,
            )
            if not (200 <= r.status_code < 400):
                return False, False
            chunk = b""
            for part in r.iter_content(chunk_size=128):
                if part:
                    chunk += part
                    if len(chunk) >= 128:
                        break
            if not chunk:
                return False, False
            if is_asset and _looks_like_html(chunk):
                return False, False
            return True, False
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            return False, True
        except Exception:
            return False, False
        finally:
            if r is not None:
                r.close()

    def probe_asset_url(self, url):
        if not url or not url.startswith("http"):
            return False
        if _is_localhost_url(url):
            return True
        candidates = self._candidate_urls(url)
        for cand_url, is_fb in candidates:
            ok, is_net_err = self._head_or_range_get(cand_url)
            if not is_fb:
                if not is_net_err:
                    self._record_direct_result(True)
                    return ok
                self._record_direct_result(False)
                continue
            if not is_net_err:
                return ok
        return False

    def probe_cms_url(self, url):
        if not url or not url.startswith("http"):
            return False
        if _is_localhost_url(url):
            return True
        sep = "&" if "?" in url else "?"
        probe_url = f"{url}{sep}ac=list"
        r = None
        try:
            r = self.session.get(
                probe_url,
                headers=ASSET_HEADERS,
                allow_redirects=True,
                stream=True,
                timeout=(3, 6),
                verify=False,
            )
            if r.status_code != 200:
                return False
            buf = b""
            for part in r.iter_content(chunk_size=1024):
                if part:
                    buf += part
                    if len(buf) >= 4096:
                        break
            if not buf or _looks_like_html(buf):
                return False
            text_sample = buf.decode("utf-8", errors="ignore").lower()
            return any(m in text_sample for m in CMS_MARKERS)
        except Exception:
            return False
        finally:
            if r is not None:
                r.close()


def _probe_batch(urls, probe_fn, max_workers=16):
    url_list = list(set(u for u in urls if u))
    results = {}
    if not url_list:
        return results
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(probe_fn, u): u for u in url_list}
        for fut in concurrent.futures.as_completed(future_map):
            u = future_map[fut]
            try:
                results[u] = bool(fut.result())
            except Exception:
                results[u] = False
    return results


def _merge_parses(all_parses, max_parses):
    out = []
    seen = set()
    for p in all_parses:
        if not isinstance(p, dict):
            continue
        url = str(p.get("url") or "").strip()
        name = str(p.get("name") or "").strip()
        fp = url.lower() if url else (name.lower(), str(p.get("type", "")))
        if fp in seen:
            continue
        seen.add(fp)
        out.append(p)
        if len(out) >= max_parses:
            break
    return out


def _merge_doh(all_doh):
    out = []
    seen = set()
    for d in all_doh:
        if not isinstance(d, dict):
            continue
        url = str(d.get("url") or "").strip().lower()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(d)
    return out


def _merge_rules(all_rules):
    out = []
    seen = set()
    for r in all_rules:
        if not isinstance(r, dict):
            continue
        try:
            fp = (
                str(r.get("name") or "").strip(),
                tuple(str(h) for h in (r.get("hosts") or [])),
                tuple(str(x) for x in (r.get("regex") or [])),
                tuple(str(x) for x in (r.get("script") or [])),
            )
        except Exception:
            fp = json.dumps(r, ensure_ascii=False, sort_keys=True)
        if fp in seen:
            continue
        seen.add(fp)
        out.append(r)
    return out


def _merge_flags(all_flags):
    out = []
    seen = set()
    for fl in all_flags:
        s = str(fl).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def build_merged_config(
    raw_sources,
    rules_path="./clean_rules.json",
    github_fallback_mirrors=None,
    direct_github_failed=False,
):
    """
    Build a cleaned, probed, deduplicated single-repo TVBox configuration dict.

    raw_sources: list of {"name": str, "url": str, "path": str, "text": str}
                 where text is already decrypted, relative `./` resolved (if desired),
                 and NOT yet rewritten to mirror domains.
    """
    t0 = time.perf_counter()
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    rules = load_rules(rules_path)
    bl_names = [s.lower() for s in rules.get("blacklist_name_keywords", []) if s]
    bl_keys = {s.lower() for s in rules.get("blacklist_keys", []) if s}
    bl_apis = [s.lower() for s in rules.get("blacklist_apis", []) if s]
    wl_names = [s.lower() for s in rules.get("whitelist_name_keywords", []) if s]
    keep_single = {s.lower() for s in rules.get("keep_single_apis", []) if s}
    source_priority = list(rules.get("source_priority", []))
    max_sites = int(rules.get("max_sites", 120))
    validate_cms = bool(rules.get("validate_cms", True))
    validate_lives = bool(rules.get("validate_lives", True))
    max_lives = int(rules.get("max_lives", 20))
    max_parses = int(rules.get("max_parses", 20))

    priority_index = {name: idx for idx, name in enumerate(source_priority)}
    ordered_sources = [
        item for _, item in sorted(
            enumerate(raw_sources),
            key=lambda pair: (priority_index.get(pair[1].get("name", ""), len(priority_index)), pair[0]),
        )
    ]

    sources_parsed = 0
    sources_skipped = 0
    raw_sites_count = 0
    blacklisted_count = 0
    candidates = []
    fp_to_idx = {}
    all_parses = []
    all_lives = []
    all_doh = []
    all_rules = []
    all_flags = []
    top_spiders = []
    wallpaper = ""

    print("=" * 60)
    print(f"[CLEAN] 开始清洗聚合（共 {len(ordered_sources)} 个候选源）...")

    for src in ordered_sources:
        src_name = src.get("name", "unknown")
        base_path = src.get("path", "")
        obj = parse_config_text(src_name, src.get("text", ""))
        if obj is None:
            sources_skipped += 1
            continue
        sources_parsed += 1

        if not wallpaper and isinstance(obj.get("wallpaper"), str) and obj["wallpaper"].strip():
            wallpaper = resolve_relative_str(obj["wallpaper"].strip(), base_path)

        source_spider = resolve_relative_str(str(obj.get("spider") or "").strip(), base_path)
        if source_spider and source_spider.startswith("http"):
            top_spiders.append(source_spider)

        if isinstance(obj.get("parses"), list):
            all_parses.extend(resolve_relative_value(obj["parses"], base_path))
        if isinstance(obj.get("lives"), list):
            all_lives.extend(resolve_relative_value(obj["lives"], base_path))
        if isinstance(obj.get("doh"), list):
            all_doh.extend(obj["doh"])
        if isinstance(obj.get("rules"), list):
            all_rules.extend(obj["rules"])
        if isinstance(obj.get("flags"), list):
            all_flags.extend(obj["flags"])

        for raw_site in obj.get("sites", []):
            if not isinstance(raw_site, dict):
                continue
            raw_sites_count += 1
            site = resolve_relative_value(copy.deepcopy(raw_site), base_path)
            if "type" in site:
                site["type"] = _normalize_site_type(site["type"])

            site_type = site.get("type")
            api = str(site.get("api") or "").strip()
            existing_jar = str(site.get("jar") or "").strip()

            # Jar 依赖下沉（防串包核心）
            if site_type == 3 and not existing_jar and api.startswith("csp_") and source_spider:
                site["jar"] = source_spider

            if _matches_blacklist(site, bl_names, bl_keys, bl_apis):
                blacklisted_count += 1
                continue

            jar_base = canonical_url(site.get("jar") or "")
            api_fp = canonical_url(api) if api.startswith("http") else api
            ext_fp = _canonical_ext_str(site.get("ext"))
            fp = (api_fp, ext_fp, jar_base)
            is_wl = _matches_whitelist(site, wl_names)
            entry = {
                "site": site,
                "source": src_name,
                "is_wl": is_wl,
                "order": len(candidates),
            }
            if fp in fp_to_idx:
                prev_idx = fp_to_idx[fp]
                if is_wl and not candidates[prev_idx]["is_wl"]:
                    entry["order"] = candidates[prev_idx]["order"]
                    candidates[prev_idx] = entry
                continue
            fp_to_idx[fp] = len(candidates)
            candidates.append(entry)

    pre_probe_count = len(candidates)
    print(
        f"[CLEAN] 解析完成: 成功 {sources_parsed} 源, 跳过 {sources_skipped} 源 | "
        f"原始站点 {raw_sites_count} -> 黑名单剔除 {blacklisted_count} -> "
        f"预去重候选 {pre_probe_count}"
    )

    prober = _Prober(
        fallback_mirrors=github_fallback_mirrors,
        direct_github_failed=direct_github_failed,
    )
    try:
        # Stage A: Probe unique external Jar URLs
        jar_urls = set()
        for entry in candidates:
            jar_val = str(entry["site"].get("jar") or "").strip()
            if jar_val:
                jar_base = jar_val.split(";", 1)[0].strip()
                if jar_base.startswith("http"):
                    jar_urls.add(jar_base)
        jar_status = _probe_batch(jar_urls, prober.probe_asset_url, max_workers=16)

        after_jar = []
        dead_jar_dropped = 0
        for entry in candidates:
            jar_val = str(entry["site"].get("jar") or "").strip()
            if jar_val:
                jar_base = jar_val.split(";", 1)[0].strip()
                if jar_base.startswith("http") and not jar_status.get(jar_base, False):
                    dead_jar_dropped += 1
                    continue
            after_jar.append(entry)

        alive_jar_count = sum(1 for ok in jar_status.values() if ok)
        print(
            f"[CLEAN] Stage A (Jar 测活): 探测 {len(jar_urls)} 个, 存活 {alive_jar_count} 个, "
            f"剔除站点 {dead_jar_dropped} 个 (剩余 {len(after_jar)})"
        )

        # Stage B: Probe unique external script api & ext URLs
        asset_urls = set()
        for entry in after_jar:
            s = entry["site"]
            t = s.get("type")
            api = str(s.get("api") or "").strip()
            if t not in (0, 1) and api.startswith("http"):
                api_base = api.split(";", 1)[0].strip()
                if api_base.startswith("http") and not _is_localhost_url(api_base):
                    asset_urls.add(api_base)
            ext_url = _extract_http_ext_url(s.get("ext"))
            if ext_url:
                asset_urls.add(ext_url)
        asset_status = _probe_batch(asset_urls, prober.probe_asset_url, max_workers=16)

        after_assets = []
        dead_asset_dropped = 0
        for entry in after_jar:
            s = entry["site"]
            t = s.get("type")
            dead = False
            api = str(s.get("api") or "").strip()
            if t not in (0, 1) and api.startswith("http"):
                api_base = api.split(";", 1)[0].strip()
                if api_base.startswith("http") and not _is_localhost_url(api_base):
                    if not asset_status.get(api_base, False):
                        dead = True
            if not dead:
                ext_url = _extract_http_ext_url(s.get("ext"))
                if ext_url and not asset_status.get(ext_url, False):
                    dead = True
            if dead:
                dead_asset_dropped += 1
                continue
            after_assets.append(entry)

        alive_asset_count = sum(1 for ok in asset_status.values() if ok)
        print(
            f"[CLEAN] Stage B (脚本/ext 测活): 探测 {len(asset_urls)} 个, 存活 {alive_asset_count} 个, "
            f"剔除站点 {dead_asset_dropped} 个 (剩余 {len(after_assets)})"
        )

        # Stage C: Probe CMS type 0/1 sites
        dead_cms_dropped = 0
        cms_probed_count = 0
        if validate_cms:
            cms_urls = set()
            for entry in after_assets:
                s = entry["site"]
                if s.get("type") in (0, 1):
                    api = str(s.get("api") or "").strip()
                    if api.startswith("http") and not _is_localhost_url(api):
                        cms_urls.add(api)
            cms_probed_count = len(cms_urls)
            cms_status = _probe_batch(cms_urls, prober.probe_cms_url, max_workers=16)

            after_cms = []
            for entry in after_assets:
                s = entry["site"]
                if s.get("type") in (0, 1):
                    api = str(s.get("api") or "").strip()
                    if api.startswith("http") and not _is_localhost_url(api):
                        if not cms_status.get(api, False):
                            dead_cms_dropped += 1
                            continue
                after_cms.append(entry)
            alive_cms_count = sum(1 for ok in cms_status.values() if ok)
            print(
                f"[CLEAN] Stage C (CMS ?ac=list 探活): 探测 {cms_probed_count} 个, 存活 {alive_cms_count} 个, "
                f"剔除站点 {dead_cms_dropped} 个 (剩余 {len(after_cms)})"
            )
        else:
            after_cms = after_assets
            print("[CLEAN] Stage C (CMS 探活): 已关闭")

        # Stage D: Optional lives dedup & probing
        dedup_lives = []
        seen_live_urls = set()
        for lv in all_lives:
            if not isinstance(lv, dict):
                continue
            lv_url = str(lv.get("url") or "").strip()
            if not lv_url or not lv_url.startswith("http"):
                continue
            lv_url_l = lv_url.lower()
            if any(pat in lv_url_l for pat in bl_apis):
                continue
            lv_canon = canonical_url(lv_url)
            if lv_canon in seen_live_urls:
                continue
            seen_live_urls.add(lv_canon)
            dedup_lives.append(lv)
            if len(dedup_lives) >= max_lives * 2:
                break

        if validate_lives and dedup_lives:
            live_urls = [str(lv["url"]).strip().split(";", 1)[0] for lv in dedup_lives]
            live_status = _probe_batch(live_urls, prober.probe_asset_url, max_workers=16)
            final_lives = [
                lv for lv in dedup_lives
                if live_status.get(str(lv["url"]).strip().split(";", 1)[0], False)
            ][:max_lives]
            print(f"[CLEAN] Stage D (Lives 测活): 候选 {len(dedup_lives)} 条 -> 保留 {len(final_lives)} 条")
        else:
            final_lives = dedup_lives[:max_lives]
            print(f"[CLEAN] Stage D (Lives 去重): 保留 {len(final_lives)} 条")
    finally:
        prober.close()

    # Keep-single filtering + normalized name dedup (whitelist/priority wins)
    after_cms.sort(key=lambda e: (0 if e["is_wl"] else 1, e["order"]))

    kept = []
    seen_single = set()
    seen_names = set()
    single_dropped = 0
    name_dup_dropped = 0

    for entry in after_cms:
        s = entry["site"]
        api_l = str(s.get("api") or "").strip().lower()
        key_l = str(s.get("key") or "").strip().lower()
        norm_name = re.sub(r"\s+", "", str(s.get("name") or "")).lower()

        single_tag = None
        if api_l in keep_single:
            single_tag = f"api:{api_l}"
        elif key_l in keep_single:
            single_tag = f"key:{key_l}"

        if single_tag is not None:
            if single_tag in seen_single:
                single_dropped += 1
                continue
            seen_single.add(single_tag)

        if norm_name in seen_names:
            name_dup_dropped += 1
            continue
        seen_names.add(norm_name)
        kept.append(entry)

    final_entries = kept[:max_sites]

    # Ensure globally unique keys
    final_sites = []
    used_keys = set()
    for idx, entry in enumerate(final_entries, 1):
        s = entry["site"]
        base_key = str(s.get("key") or "").strip() or f"site_{idx}"
        unique_key = base_key
        suffix = 2
        while unique_key in used_keys:
            unique_key = f"{base_key}_{suffix}"
            suffix += 1
        s["key"] = unique_key
        used_keys.add(unique_key)
        final_sites.append(s)

    # Top-level spider: most referenced alive jar among final sites
    jar_base_counts = Counter()
    jar_base_to_full = {}
    for s in final_sites:
        jar_val = str(s.get("jar") or "").strip()
        if not jar_val:
            continue
        base = canonical_url(jar_val)
        jar_base_counts[base] += 1
        if base not in jar_base_to_full:
            jar_base_to_full[base] = jar_val

    top_spider = ""
    if jar_base_counts:
        most_common_base, _ = jar_base_counts.most_common(1)[0]
        top_spider = jar_base_to_full[most_common_base]
    else:
        for sp in top_spiders:
            if jar_status.get(sp.split(";", 1)[0].strip(), False):
                top_spider = sp
                break

    merged = {}
    if top_spider:
        merged["spider"] = top_spider
    if wallpaper:
        merged["wallpaper"] = wallpaper
    merged["sites"] = final_sites
    if final_lives:
        merged["lives"] = final_lives
    merged_parses = _merge_parses(all_parses, max_parses)
    if merged_parses:
        merged["parses"] = merged_parses
    merged_doh = _merge_doh(all_doh)
    if merged_doh:
        merged["doh"] = merged_doh
    merged_rules = _merge_rules(all_rules)
    if merged_rules:
        merged["rules"] = merged_rules
    merged_flags = _merge_flags(all_flags)
    if merged_flags:
        merged["flags"] = merged_flags

    elapsed = round(time.perf_counter() - t0, 1)
    stats = {
        "sources_parsed": sources_parsed,
        "sources_skipped": sources_skipped,
        "raw_sites": raw_sites_count,
        "blacklisted": blacklisted_count,
        "pre_probe": pre_probe_count,
        "dead_jar_dropped": dead_jar_dropped,
        "dead_asset_dropped": dead_asset_dropped,
        "dead_cms_dropped": dead_cms_dropped,
        "single_dropped": single_dropped,
        "name_dup_dropped": name_dup_dropped,
        "after_dedup": len(kept),
        "final_sites": len(final_sites),
        "alive_jars": len(jar_base_counts),
        "total_alive_jars": alive_jar_count,
        "lives_count": len(final_lives),
        "parses_count": len(merged_parses),
        "elapsed_sec": elapsed,
    }
    print(
        f"[CLEAN] 聚合完成: 保留 {len(final_sites)}/{len(kept)} 站点 "
        f"(keep_single 去重 {single_dropped}, 同名去重 {name_dup_dropped}) | "
        f"引用存活 Jar {len(jar_base_counts)} 个 | 耗时 {elapsed}s"
    )
    print("=" * 60)
    return merged, stats

import base64
import datetime
import json
import os
import re
import time
import requests
import urllib3
from Crypto.Cipher import AES
import merge_cleaner

LEGAL_SHIELD = """
// 技术处理声明 (绑定至输出文件)
// 本文件由技术工具自动生成，开发者：
//   a) 未创建/修改任何实质内容
//   b) 不知晓具体数据内容
//   c) 已通过The Unlicense放弃所有权利
// 原始数据责任完全归属配置提供者
"""

REQUEST_TIMEOUT = (8, 15)
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}
FETCH_FALLBACK_MIRRORS = [
    "https://gh-proxy.com/https://raw.githubusercontent.com",
    "https://hk.gh-proxy.com/https://raw.githubusercontent.com",
]
_direct_github_failures = 0

GITHUB_RAW_RE = re.compile(
    r"""(['"])https://github\.com/([^/\s'"]+/[^/\s'"]+)/raw/(?:refs/heads/)?([^/\s'"]+)/"""
)
RAW_GHUSER_RE = re.compile(
    r"""(['"])https://raw\.githubusercontent\.com/([^/\s'"]+/[^/\s'"]+)/+(?:refs/heads/)?([^/\s'"]+)/"""
)
GITHUB_URL_RAW_RE = re.compile(
    r"""^https://github\.com/([^/\s]+/[^/\s]+)/raw/(?:refs/heads/)?(.+)$"""
)
RAW_URL_GHUSER_RE = re.compile(
    r"""^https://raw\.githubusercontent\.com/([^/\s]+/[^/\s]+)/+(?:refs/heads/)?(.+)$"""
)


def rewrite_urls(req_text, url_name, url_path, mirror, is_jsdelivr):
    if url_name != "gaotianliuyun_0707" and url_path:
        req_text = req_text.replace("'./", "'" + url_path) \
            .replace('"./', '"' + url_path)
    if is_jsdelivr:
        repl = lambda m: f"{m.group(1)}{mirror}/{m.group(2)}@{m.group(3)}/"
    else:
        repl = lambda m: f"{m.group(1)}{mirror}/{m.group(2)}/{m.group(3)}/"
    req_text = GITHUB_RAW_RE.sub(repl, req_text)
    req_text = RAW_GHUSER_RE.sub(repl, req_text)
    return req_text


def main():
    print("""
    !!! 技术工具声明 !!!
    本脚本仅为开源技术工具，功能仅限于:
    1. 读取本地配置(url.example.json 与 clean_rules.json)
    2. 对公开配置链接执行自动化格式解析、连通性探活、规则过滤去重与镜像域名替换
    3. 生成转换后的单仓配置文件、聚合配置(merged.json)及合集索引(collection.json)
    
    本工具不生产、不托管、不存储任何音视频媒体及第三方二进制文件(如 .jar)
    不对第三方链接指向的实质内容进行人工审核或背书，最终内容由原始配置提供者负责
    """)
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    with open('./url.example.json', 'r', encoding='utf-8') as f:
        urlJson = json.load(f)

    reList = [
        "https://wget.la/https://raw.githubusercontent.com",          # 0: 高速反代（替换偏慢的 ghproxy.net）
        "https://testingcf.jsdelivr.net/gh",                          # 1: jsDelivr Cloudflare（替换失效的 raw.gitmirror.com）
        "https://gcore.jsdelivr.net/gh",                              # 2: jsDelivr Gcore（保留）
        "https://hk.gh-proxy.com/https://raw.githubusercontent.com",  # 3: 香港反代（替换失效的 ghfast.top）
        "https://gh-proxy.com/https://raw.githubusercontent.com",     # 4: 主站反代（保留）
        "https://fastly.jsdelivr.net/gh",                             # 5: jsDelivr Fastly（保留）
    ]
    reRawList = [
        False, True,
        True, False,
        False, True,
    ]

    for reI in range(len(reList)):
        os.makedirs(f"./tv/{reI}", exist_ok=True)

    url_cache = {}
    raw_sources = []
    seen_merge_urls = set()
    ok_count = 0
    cache_hits = 0
    fail_count = 0

    for item in urlJson:
        url = item["url"]
        urlName = item["name"]
        urlPath = item["path"]

        if url in url_cache:
            urlData = url_cache[url]
            if urlData is None:
                print(f"[SKIP] {urlName}: 复用失败缓存，保留旧文件 ({url})")
                fail_count += 1
                continue
            cache_hits += 1
            print(f"[CACHE] {urlName}: 命中内存缓存 ({len(urlData)} chars)")
        else:
            try:
                urlData = get_json(url)
                if not is_valid_config(urlData):
                    raise ValueError("返回内容不是有效的TVBox配置（缺少JSON对象或为HTML错误页）")
                url_cache[url] = urlData
                print(f"[OK] {urlName}: 获取成功 ({len(urlData)} chars)")
            except Exception as e:
                url_cache[url] = None
                fail_count += 1
                print(f"[SKIP] {urlName}: 拉取或校验失败，跳过写入以保留旧文件 ({url}) -> {type(e).__name__}: {e}")
                continue

        for reI in range(len(reList)):
            reqText = rewrite_urls(urlData, urlName, urlPath, reList[reI], reRawList[reI])
            out_path = f"./tv/{reI}/{urlName}.json"
            with open(out_path, "w", encoding="utf-8") as fp:
                fp.write(reqText)
        if url not in seen_merge_urls:
            seen_merge_urls.add(url)
            expanded_text = urlData
            if urlName != "gaotianliuyun_0707" and urlPath:
                expanded_text = expanded_text.replace("'./", "'" + urlPath) \
                    .replace('"./', '"' + urlPath)
            raw_sources.append({
                "name": urlName,
                "url": url,
                "path": urlPath,
                "text": expanded_text,
            })
        ok_count += 1

    print(f"处理完成: 成功 {ok_count} 条（其中缓存命中 {cache_hits} 条），失败跳过 {fail_count} 条。")

    # 清洗聚合生成 ./tv/{0..5}/merged.json
    merge_stats = None
    try:
        merged_dict, merge_stats = merge_cleaner.build_merged_config(
            raw_sources,
            rules_path="./clean_rules.json",
            github_fallback_mirrors=FETCH_FALLBACK_MIRRORS,
            direct_github_failed=(_direct_github_failures >= 2),
        )
        if merged_dict and merged_dict.get("sites"):
            merged_raw_text = json.dumps(merged_dict, ensure_ascii=False, indent=2)
            for reI in range(len(reList)):
                merged_out = rewrite_urls(merged_raw_text, "merged", "", reList[reI], reRawList[reI])
                with open(f"./tv/{reI}/merged.json", "w", encoding="utf-8") as fp:
                    fp.write(merged_out)
            print(f"[CLEAN] 已输出 ./tv/0/merged.json ~ ./tv/{len(reList) - 1}/merged.json")
        else:
            print("[CLEAN-WARN] 未产生有效聚合站点，跳过写入 merged.json")
    except Exception as e:
        print(f"[CLEAN-WARN] 清洗聚合阶段异常，保留单仓输出 -> {type(e).__name__}: {e}")

    # collection.json 仅收录包含 '_' 且目标文件实际存在且非重复 URL 的条目，并将 merged.json 置顶
    # 若本次上游临时失败但本地存在历史文件，则保留该历史条目，避免订阅突然消失
    for reI in range(len(reList)):
        collectionJson = {"urls": []}
        if os.path.isfile(f"./tv/{reI}/merged.json"):
            collectionJson["urls"].append({
                "url": "./merged.json",
                "name": "清洗聚合"
            })
        seen_urls = set()
        for item in urlJson:
            urlName = item["name"]
            url = item["url"]
            if "_" not in urlName or url in seen_urls:
                continue
            out_path = f"./tv/{reI}/{urlName}.json"
            if not os.path.isfile(out_path):
                continue
            seen_urls.add(url)
            collectionJson["urls"].append({
                "url": "./" + urlName + ".json",
                "name": urlName
            })
        collectionJson_data = json.dumps(collectionJson, ensure_ascii=False, indent=4)
        with open(f"./tv/{reI}/collection.json", "w", encoding="utf-8") as fp:
            fp.write(collectionJson_data)

    now = datetime.datetime.now()
    with open('README.md', "w", encoding='utf-8') as fp:
        fp.write("# [![Powered by DartNode](https://dartnode.com/branding/DN-Open-Source-sm.png)](https://dartnode.com \"Powered by DartNode - Free VPS for Open Source\") \n\n")
        fp.write("""## 免责声明 (Disclaimer)

### 1. 权利声明
本仓库**原创脚本及规则代码**（如 `autoUrl.py`、`merge_cleaner.py`、`clean_rules.json`）遵循 **The Unlicense** 协议：
- 原创代码归属于公共领域（Public Domain），作者已永久放弃一切著作权及相关权利
- **允许任何人在全球范围内无条件地使用、复制、修改、商业应用及分发**
- 引用的第三方配置及外部资源权利仍归原提供者所有

### 2. 无担保声明 (No Warranty)
本仓库内容按 **"原样"（AS IS）** 提供：
- **不提供任何明示或暗示的担保**，包括但不限于：
  - 适销性 (Merchantability)
  - 特定用途适用性 (Fitness for Purpose)
  - 准确性 (Accuracy) 或持续性服务 (Continuous Availability)
- 作者不对功能缺失、数据丢失或服务中断负责

### 3. 用户责任 (Your Responsibility)
您理解并同意：
- 使用行为必须**遵守所在国家/地区的法律法规**
- 需自行评估内容合法性及技术风险
- 对使用导致的**任何直接/间接后果承担全部责任**
-  **[详细技术免责声明](./TECHNICAL_DISCLAIMER.md)**

### 4. 第三方内容 (Third-party Content)
- 本项目仅为**自动化技术工具**（对公开网络链接执行格式解析、连通性探活、规则过滤去重与镜像域名替换）
- 不生产、托管或存储任何音视频媒体及第三方二进制文件（如 `.jar`），亦不对第三方链接指向的实质内容进行人工审核或背书
- 引用的第三方数据源及聚合索引指向的资源均由原提供者负责
- **不认可任何被处理的第三方内容**

### 5. DMCA 与内容移除政策
尊重知识产权。如果您是版权所有者，并认为本仓库引用的内容侵犯了您的合法权益，请按照以下流程与我们联系：
- 在仓库的 "Issues" 页面创建一个新的 Issue。
- 提供充分的版权证明材料。
- 提供您希望移除的具体链接。
承诺在收到有效通知后的48小时内进行审查和处理（包括从 `url.example.json` 移除整源，或通过 `clean_rules.json` 屏蔽指定站点/域名并重新生成 `merged.json`）。这是我们遵守 DMCA “安全港”条款的承诺。

""")
        fp.write("本次自动测试时间为：" + now.strftime("%Y-%m-%d %H:%M:%S") + "\n\n")
        if merge_stats:
            fp.write(
                f"本次清洗聚合统计：合并 {merge_stats['sources_parsed']} 个源，"
                f"原始站点 {merge_stats['raw_sites']} 个 -> 清洗后有效站点 {merge_stats['final_sites']} 个，"
                f"验活 Jar {merge_stats['alive_jars']} 个（见各目录 merged.json）。\n\n"
            )
        fp.write("测试示例为url.example.json\n\n")
        fp.write("感谢各位大佬的无私奉献.\n\n")


def get_json(url):
    key = url.split(";")[2] if ";" in url else ""
    url = url.split(";")[0] if ";" in url else url
    data = get_data(url)
    if not data:
        raise ValueError("响应内容为空")
    if is_valid_json(data):
        return data
    if "**" in data:
        data = base64_decode(data)
    if data.startswith("2423"):
        data = cbc_decrypt(data)
    if key:
        data = ecb_decrypt(data, key)
    return data


def get_ext(ext):
    try:
        return base64_decode(get_data(ext[4:]))
    except Exception:
        return ""


def _to_github_raw_suffix(url):
    m = GITHUB_URL_RAW_RE.match(url) or RAW_URL_GHUSER_RE.match(url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _http_get(url):
    urlReq = requests.get(
        url,
        headers=REQUEST_HEADERS,
        timeout=REQUEST_TIMEOUT,
        verify=False,
    )
    urlReq.raise_for_status()
    return urlReq.text


def get_data(url):
    global _direct_github_failures
    if not url.startswith("http"):
        return ""

    gh_suffix = _to_github_raw_suffix(url)
    if not gh_suffix:
        return _http_get(url)

    # 优先直连 GitHub；若连续 2 次因网络超时/连接失败无法直连（如本地网络受限），自动切换备用反代回退
    if _direct_github_failures < 2:
        try:
            text = _http_get(url)
            _direct_github_failures = 0
            return text
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as direct_err:
            _direct_github_failures += 1
            last_err = direct_err
    else:
        last_err = None

    for mirror in FETCH_FALLBACK_MIRRORS:
        fallback_url = f"{mirror}/{gh_suffix}"
        try:
            return _http_get(fallback_url)
        except requests.exceptions.HTTPError:
            raise
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as mirror_err:
            last_err = mirror_err

    if last_err is not None:
        raise last_err
    return _http_get(url)


def ecb_decrypt(data, key):
    spec = AES.new(pad_end(key).encode(), AES.MODE_ECB)
    return spec.decrypt(bytes.fromhex(data)).decode("utf-8")


def cbc_decrypt(data):
    decode = bytes.fromhex(data).decode().lower()
    key = pad_end(decode[decode.index("$#") + 2:decode.index("#$")])
    iv = pad_end(decode[-13:])
    key_spec = AES.new(key.encode(), AES.MODE_CBC, iv.encode())
    data = data[data.index("2324") + 4:-26]
    decrypt_data = key_spec.decrypt(bytes.fromhex(data))
    return decrypt_data.decode("utf-8")


def base64_decode(data):
    extract = extract_base64(data)
    return base64.b64decode(extract).decode("utf-8") if extract else data


def extract_base64(data):
    match = re.search(r"[A-Za-z0-9]{8}\*\*", data)
    return data[data.index(match.group()) + 10:] if match else ""


def pad_end(key):
    return key + "0000000000000000"[:16 - len(key)]


def is_valid_json(json_str):
    try:
        json.loads(json_str)
        return True
    except json.JSONDecodeError:
        return False


def is_valid_config(data):
    if not isinstance(data, str):
        return False
    stripped = data.lstrip("\ufeff \t\r\n")
    if not stripped:
        return False
    lower_head = stripped[:64].lower()
    if lower_head.startswith(("<!doctype", "<html", "<?xml")):
        return False
    return "{" in stripped


if __name__ == "__main__":
    main()

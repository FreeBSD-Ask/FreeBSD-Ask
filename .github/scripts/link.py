#!/usr/bin/env python3
import re
import sys
import os
import time
import json
import random
import hashlib
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import urlparse
from tqdm import tqdm

# ================= 基本配置 =================

CACHE_FILE = "archive_cache.json"
MAX_WORKERS = 3 
THREAD_DELAY = (3, 7)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
]

ARCHIVE_SERVICES = [
    {"name": "Wayback", "type": "wayback", "api": "https://web.archive.org/save/", "retries": 2, "timeout": 30},
    {"name": "Archive.ph", "type": "archive_ph", "domains": ["archive.is", "archive.today", "archive.ph"], "retries": 2, "timeout": 45},
    {"name": "Megalodon", "type": "megalodon", "api": "https://megalodon.jp/pc/get", "retries": 2, "timeout": 30}
]

SKIP_KEYWORDS = ["备份", "backup", "archive", "鱼拓", "mirror", "snapshot"]

SKIP_DOMAINS = {
    "bilibili.com",
    "www.bilibili.com",
    "freshports.org",
    "www.freshports.org",
    "man.freebsd.org",
    "bugs.freebsd.org",
    "analytics.google.com",
    "repobeats.axiom.co",
    "img.shields.io",
    "cajviewer.cnki.net",
    "web.archive.org",
    "qm.qq.com",
    "t.me",
    "play.google.com",
    "docs.bsdcn.org",
    "rewards.bing.com",
    "creativecommons.org",
    "contrib.nn.ci",
    "contrib.rocks",
}

STOP_EVENT = threading.Event()
CACHE_LOCK = threading.Lock()
PRINT_LOCK = threading.Lock()
LIST_LOCK = threading.Lock()
TASK_LOCK = threading.Lock() 

ACTIVE_TASKS = {}
SESSION_SUCCESS = []
SESSION_FAILED = []
SESSION_UPDATED_FILES = [] 

# 新增：全局进度变量
TOTAL_FILES = 0
PROCESSED_FILES = 0
SCAN_ROOT = None

# ================= UI & 日志 =================

def safe_log(msg, color="0"):
    with PRINT_LOCK:
        tqdm.write(f"[{datetime.now().strftime('%H:%M:%S')}] \033[{color}m{msg}\033[0m")

def ui_monitor_thread():
    last_line_count = 0
    while not STOP_EVENT.is_set():
        with PRINT_LOCK:
            now = time.time()
            if last_line_count > 0:
                sys.stdout.write(f"\033[{last_line_count}A")

            lines = []
            lines.append(f"\033[1;36m┏━━ 备份进度监控 (线程: {MAX_WORKERS}) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")

            # 1. 进度条板块 (新增)
            with LIST_LOCK:
                total = TOTAL_FILES
                done = PROCESSED_FILES
            
            percent = (done / total * 100) if total > 0 else 0
            bar_len = 30
            filled = int(bar_len * percent / 100)
            bar = "█" * filled + "░" * (bar_len - filled)
            
            lines.append(f"┃ 总进度: [{bar}] {percent:>5.1f}% ({done}/{total} 文件)")

            # 2. 活跃任务
            lines.append(f"\033[1;34m┣━━ 当前网络抓取 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")
            with TASK_LOCK:
                current_tasks = list(ACTIVE_TASKS.items())[:5]

            if not current_tasks:
                lines.append("┃ \033[90m暂无活跃抓取任务\033[0m")
            else:
                for task_item in current_tasks:
                    try:
                        t_id, t_info = task_item
                        t_elapsed = now - t_info.get("start_time", now)
                        t_url = t_info.get("url", "Unknown")
                        t_service = t_info.get("service", "Wait")
                        url_display = t_url[:50] + "..." if len(t_url) > 50 else t_url
                        lines.append(f"┃ [T{t_id:03}] {t_elapsed:>5.1f}s | {t_service:<10} | {url_display}")
                    except: continue

            # 3. 最新更新的文件
            lines.append(f"\033[1;32m┣━━ 最近更新的文件 (5) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")
            with LIST_LOCK:
                recent_files = SESSION_UPDATED_FILES[-5:]
            if not recent_files:
                lines.append("┃ \033[90m尚未写入任何文件\033[0m")
            else:
                for fname in reversed(recent_files):
                    lines.append(f"┃ ✔ {fname[:70]}")

            lines.append(f"\033[1;36m┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")

            out = "".join(f"\r\033[K{line}\n" for line in lines)
            sys.stdout.write(out)
            sys.stdout.flush()
            last_line_count = len(lines)
        time.sleep(0.5)

# ================= 核心逻辑 =================

def find_markdown_links(text):
    links = []
    i = 0
    n = len(text)
    while i < n:
        start = text.find("[", i)
        if start < 0:
            break
        close = text.find("]", start + 1)
        if close < 0:
            break
        # 与原正则等价：链接文本非空，且 ] 后紧跟 (
        if close == start + 1 or close + 1 >= n or text[close + 1] != "(":
            i = start + 1
            continue
        url_start = close + 2
        if not (text.startswith("http://", url_start) or text.startswith("https://", url_start)):
            i = start + 1
            continue
        depth = 1
        k = url_start
        while k < n and depth > 0:
            if text[k] == '(': depth += 1
            elif text[k] == ')': depth -= 1
            k += 1
        if depth == 0:
            links.append({"start": start, "end": k, "text": text[start + 1:close], "url": text[url_start:k - 1]})
            i = k
        else:
            i = start + 1
    return links

def should_skip_url(url):
    if not url or not url.startswith(('http://', 'https://')): return True
    try:
        host = urlparse(url).netloc.lower()
        return not host or "." not in host or host in SKIP_DOMAINS
    except: return True

ARCHIVE_RESULT_HOSTS = {
    "web.archive.org": "wayback",
    "archive.is": "archive_ph",
    "archive.today": "archive_ph",
    "archive.ph": "archive_ph",
    "megalodon.jp": "megalodon",
}

def is_archive_result(service_type, url):
    """校验存档服务返回的地址属于对应服务的已知主机，避免把任意外部地址回写正文。"""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or ARCHIVE_RESULT_HOSTS.get(host) != service_type:
        return False
    if service_type == "wayback":
        return parsed.path.startswith("/web/")
    if service_type == "archive_ph":
        return re.match(r"^/(?:[A-Za-z0-9]+|wb/\d+/)", parsed.path) is not None
    if service_type == "megalodon":
        return re.search(r"\d{4}-\d{4}", parsed.path) is not None
    return False

def is_archive_result_any(url):
    """不区分服务类型地校验缓存地址，兼容旧缓存与手工修改过的缓存条目。"""
    return any(is_archive_result(t, url) for t in set(ARCHIVE_RESULT_HOSTS.values()))

def load_cache():
    with CACHE_LOCK:
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f: return json.load(f)
            except: pass
    return {}

def save_cache_item(url_hash, data):
    with CACHE_LOCK:
        cache = {}
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE, "r", encoding="utf-8") as f: cache = json.load(f)
            except: pass
        cache[url_hash] = data
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)

def request_archive(service, url, tid):
    last_err = "Err"
    for attempt in range(1, service["retries"] + 1):
        if STOP_EVENT.is_set(): return "Stopped"
        with TASK_LOCK:
            if tid in ACTIVE_TASKS: ACTIVE_TASKS[tid].update({"service": service["name"], "attempt": attempt})
        try:
            headers = {"User-Agent": random.choice(USER_AGENTS), "Referer": url}
            if service["type"] == "wayback":
                r = requests.get(service["api"] + url, headers=headers, timeout=service["timeout"])
                if is_archive_result("wayback", r.url): return r.url
                last_err = f"HTTP {r.status_code}" if not 200 <= r.status_code < 300 else "响应未包含存档地址"
            elif service["type"] == "archive_ph":
                r = requests.post(f"https://{random.choice(service['domains'])}/submit/", data={"url": url}, headers=headers, timeout=service["timeout"])
                m = re.search(r'https?://(?:archive\.is|archive\.today|archive\.ph)/(?:[A-Za-z0-9]+|wb/\d+/)', r.text)
                if m and is_archive_result("archive_ph", m.group(0)): return m.group(0)
                last_err = f"HTTP {r.status_code}" if not 200 <= r.status_code < 300 else "响应未包含存档地址"
            elif service["type"] == "megalodon":
                r = requests.post(service["api"], data={"url": url, "agree": "1"}, headers=headers, timeout=service["timeout"])
                if is_archive_result("megalodon", r.url): return r.url
                last_err = f"HTTP {r.status_code}" if not 200 <= r.status_code < 300 else "响应未包含存档地址"
        except Exception as e: last_err = type(e).__name__
        time.sleep(random.uniform(*THREAD_DELAY))
    return last_err

def process_url_task(url):
    if should_skip_url(url): return None
    tid = threading.get_ident() % 1000
    with TASK_LOCK: ACTIVE_TASKS[tid] = {"url": url, "start_time": time.time(), "service": "Wait"}
    try:
        h = hashlib.sha256(url.encode()).hexdigest()
        cache = load_cache()
        cached = cache.get(h)
        cached_url = cached.get("archive_url") if isinstance(cached, dict) else None
        # 缓存可能来自旧版本或被人工修改，只有通过地址校验才可回写正文
        if cached_url and is_archive_result_any(cached_url):
            with LIST_LOCK: SESSION_SUCCESS.append((url, cached_url))
            return cached_url
        services = ARCHIVE_SERVICES[:]
        random.shuffle(services)
        errors = []
        for s in services:
            res = request_archive(s, url, tid)
            if isinstance(res, str) and res.startswith("http") and is_archive_result(s["type"], res):
                save_cache_item(h, {"archive_url": res, "service": s["name"]})
                with LIST_LOCK: SESSION_SUCCESS.append((url, res))
                return res
            errors.append(f"{s['name']}: {res}")
        with LIST_LOCK: SESSION_FAILED.append((url, "; ".join(errors)))
        return None
    finally:
        with TASK_LOCK: ACTIVE_TASKS.pop(tid, None)

def process_file(path):
    global PROCESSED_FILES
    # 打开解析后的真实路径并在打开前复检，避免检查后路径被替换为越界符号链接
    real_path = os.path.realpath(path)
    if SCAN_ROOT and not is_within(SCAN_ROOT, real_path):
        with LIST_LOCK: PROCESSED_FILES += 1
        return
    try:
        # 路径已由 is_within 限制在扫描根内；本地 CLI，argv 由运行者控制。
        with open(real_path, "r", encoding="utf-8") as f: content = f.read()  # codeql[py/path-injection]
    except: 
        with LIST_LOCK: PROCESSED_FILES += 1
        return

    links = find_markdown_links(content)
    todo = [l for l in links if not any(k in l["text"].lower() for k in SKIP_KEYWORDS) 
            and "[备份](" not in content[l["end"]:l["end"]+40] and not should_skip_url(l["url"])]
    
    if not todo:
        with LIST_LOCK: PROCESSED_FILES += 1
        return

    urls = list(set(l["url"] for l in todo))
    results = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(process_url_task, u): u for u in urls}
        for f in as_completed(futs): results[futs[f]] = f.result()

    new_content = content
    todo.sort(key=lambda x: x["start"], reverse=True)
    count = 0
    for l in todo:
        archived = results.get(l["url"])
        if archived:
            new_content = new_content[:l["end"]] + f" [备份]({archived})" + new_content[l["end"]:]
            count += 1

    if count > 0:
        write_path = safe_write_path(SCAN_ROOT, real_path)
        if write_path is None:
            with LIST_LOCK: PROCESSED_FILES += 1
            return
        # 以文件描述符写入；POSIX 下 O_NOFOLLOW 拒绝末段符号链接
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"): flags |= os.O_NOFOLLOW
        try:
            # 路径已由 safe_write_path 限制在扫描根内；本地 CLI，argv 由运行者控制。
            fd = os.open(write_path, flags)  # codeql[py/path-injection]
        except OSError:
            # 打开失败（权限、符号链接竞态等）只跳过该文件，不终止整轮
            with LIST_LOCK: PROCESSED_FILES += 1
            return
        with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(new_content)
        with LIST_LOCK:
            SESSION_UPDATED_FILES.append(os.path.basename(write_path))
        safe_log(f"已更新: {os.path.basename(write_path)} (+{count})", "32")
    
    # 文件处理结束，增加进度计数
    with LIST_LOCK:
        PROCESSED_FILES += 1

# ================= 递归收集文件 =================

def is_within(root, path):
    """判断 path 解析真实路径后是否仍位于 root 之内。"""
    try:
        root_real = os.path.realpath(root)
        path_real = os.path.realpath(path)
        common = os.path.commonpath([root_real, path_real])
        return os.path.normcase(common) == os.path.normcase(root_real)
    except ValueError:
        return False

def safe_write_path(root, path):
    """返回限制在 root 内且不含 .. 段的真实写入路径；越界或无法解析时返回 None。"""
    if not root:
        return None
    try:
        root_real = os.path.realpath(root)
        path_real = os.path.realpath(path)
        rel = os.path.relpath(path_real, root_real)
    except ValueError:
        return None
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        return None
    return os.path.join(root_real, rel)

def collect_md_files(path):
    """收集扫描根内的 .md 文件，不跟随符号链接。

    先解析真实路径并以扫描根为前缀校验，越界路径直接跳过。realpath 与 startswith
    的组合对应 CodeQL 的 PathNormalization 与 SafeAccessCheck，这三处文件系统
    调用的路径注入告警因此消除；语义上也阻止了经 .. 或符号链接越出扫描根。
    """
    md_files = []
    if not SCAN_ROOT:
        return md_files
    real_path = os.path.realpath(path)
    # 根自身以根路径为前缀，子路径须以根路径加分隔符为前缀，
    # 避免与扫描根同名前缀的兄弟目录（如根为 /a/b 时的 /a/bc）混入
    prefix = SCAN_ROOT if real_path == SCAN_ROOT else SCAN_ROOT + os.sep
    if not real_path.startswith(prefix):
        return md_files
    if os.path.isfile(real_path) and real_path.endswith(".md"):
        md_files.append(real_path)
    elif os.path.isdir(real_path):
        for entry in os.scandir(real_path):
            # 不跟随符号链接，避免经链接读写到扫描根之外
            if entry.is_symlink(): continue
            md_files.extend(collect_md_files(entry.path))
    return md_files

# ================= 主函数 =================

def main():
    global TOTAL_FILES, SCAN_ROOT
    if len(sys.argv) != 2:
        print("用法: python link.py <文件或目录>")
        return 2

    target = sys.argv[1]
    if not is_within(os.getcwd(), target):
        print("错误: 目标路径必须位于当前工作目录内。")
        return 1
    SCAN_ROOT = os.path.realpath(target)
    
    # 递归收集文件
    all_files = collect_md_files(target)
    
    TOTAL_FILES = len(all_files)
    if TOTAL_FILES == 0:
        print("错误: 未找到任何 .md 文件。")
        return 1

    ui = threading.Thread(target=ui_monitor_thread, daemon=True)
    ui.start()

    try:
        for f_path in all_files:
            if STOP_EVENT.is_set(): break
            process_file(f_path)
    except KeyboardInterrupt:
        STOP_EVENT.set()
    finally:
        STOP_EVENT.set()
        time.sleep(1)
        print("\n" + "="*50)
        if SESSION_FAILED:
            print(f"警告：{len(SESSION_FAILED)} 个 URL 未能归档：")
            for failed_url, err in SESSION_FAILED:
                print(f"  - {failed_url}（{err}）")
            print(f"::warning::{len(SESSION_FAILED)} 个 URL 未能归档，详见上方清单")
        print(f"完成！共处理 {PROCESSED_FILES} 个文件。")
    return 0

if __name__ == "__main__":
    sys.exit(main())

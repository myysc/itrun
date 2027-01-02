#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
精简版 IPTV 源测速脚本（含 RTMP 探测）
- 订阅: https://raw.githubusercontent.com/zhoujck/iptv/refs/heads/main/live.txt
- 并发测速 (HTTP/HTTPS 下载测速 + RTMP/RTMPS 连通性探测)
- 通过的结果保存为 live.txt
"""

import os
import re
import time
import warnings
import threading
import subprocess
import concurrent.futures
from urllib.parse import urlparse

import requests

# --------------------------
# 配置
# --------------------------
SUBSCRIBE_URL = "https://raw.githubusercontent.com/zhoujck/iptv/refs/heads/main/live.txt"

OUTPUT_FILE = "live.txt"
LOG_FILE = "sort.log"

SPEED_THRESHOLD = 300        # KB/s，速度阈值（仅 HTTP/HTTPS 生效）
SPEED_TEST_DURATION = 5      # 最长测速时长（秒）
SPEED_EARLY_SECONDS = 1      # 至少测 1 秒后才可提前结束
MAX_WORKERS = 10             # 并发线程数
HTTPS_VERIFY = False         # 是否验证 HTTPS 证书
DOWNLOAD_TIMEOUT = 15        # 订阅下载超时（秒）
RTMP_TIMEOUT = 10            # RTMP 探测超时（秒）

# 抑制 SSL 警告
warnings.filterwarnings('ignore', message='Unverified HTTPS request')
requests.packages.urllib3.disable_warnings()

# 全局
log_lock = threading.Lock()
passed_results = []          # [(name, url, speed, protocol)]


# --------------------------
# 日志
# --------------------------
def write_log(message):
    with log_lock:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")


# --------------------------
# 依赖检查
# --------------------------
def check_dependencies():
    """检查 ffmpeg 是否可用（RTMP 探测需要）"""
    try:
        result = subprocess.run(['ffmpeg', '-version'],
                                capture_output=True, text=True)
        if result.returncode != 0:
            print("⚠️ ffmpeg 不可用，RTMP 源将被跳过")
            return False
        return True
    except FileNotFoundError:
        print("⚠️ 未找到 ffmpeg，RTMP 源将被跳过（如需支持请安装 ffmpeg 并加入 PATH）")
        return False
    except Exception as e:
        print(f"⚠️ 检查 ffmpeg 异常: {str(e)}")
        return False


HAS_FFMPEG = False  # 由 main() 初始化


# --------------------------
# 订阅下载 + 解析
# --------------------------
def download_subscribe(url):
    """下载订阅内容"""
    print(f"🌐 正在下载订阅源: {url}")
    try:
        resp = requests.get(url, timeout=DOWNLOAD_TIMEOUT, verify=HTTPS_VERIFY)
        resp.raise_for_status()
        print(f"✅ 下载成功，共 {len(resp.text)} 字符")
        return resp.text
    except requests.exceptions.RequestException as e:
        print(f"❌ 下载订阅源失败: {str(e)}")
        return ""


def parse_m3u(content):
    """解析 M3U 格式，返回 [{name, url, logo, group}]"""
    channels = []
    current = None

    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue

        if line.startswith('#EXTINF:'):
            if current is not None:
                channels.append(current)

            name_match = re.search(r'tvg-name\s*=\s*"([^"]*)"', line)
            name = name_match.group(1) if name_match else '未知频道'

            logo_match = re.search(r'tvg-logo\s*=\s*"([^"]*)"', line)
            group_match = re.search(r'group-title\s*=\s*"([^"]*)"', line)

            display_name = name
            if ',' in line:
                parts = line.split(',')
                if len(parts) > 1 and parts[-1].strip():
                    display_name = parts[-1].strip()

            current = {
                'name': display_name or name,
                'logo': logo_match.group(1) if logo_match else '',
                'group': group_match.group(1) if group_match else '',
                'url': None,
            }

        elif line and not line.startswith('#'):
            if current is not None:
                current['url'] = line.strip()
                channels.append(current)
                current = None
            else:
                channels.append({
                    'name': '匿名频道',
                    'logo': '',
                    'group': '',
                    'url': line.strip(),
                })

        elif line.startswith('#EXTM3U'):
            continue

    if current is not None:
        channels.append(current)

    return channels


def parse_txt(content):
    """解析 TXT 格式: 频道名,url1#url2"""
    channels = []
    for line in content.split('\n'):
        line = line.strip()
        if ',' not in line:
            continue
        try:
            name, urls = line.split(',', 1)
            name = name.strip()
            if not name or not urls:
                continue
            for url in urls.split('#'):
                clean_url = url.split('$')[0].strip()
                if clean_url and urlparse(clean_url).scheme in ('http', 'https', 'rtmp', 'rtmps'):
                    channels.append({
                        'name': name,
                        'logo': '',
                        'group': '',
                        'url': clean_url,
                    })
        except Exception as e:
            write_log(f"❌ 解析TXT失败: {str(e)} ← {line}")
    return channels


def parse_content(content):
    """自动识别格式并解析"""
    if '#EXTM3U' in content or '#EXTINF' in content:
        print("📋 识别为 M3U 格式")
        return parse_m3u(content)
    print("📋 识别为 TXT 格式")
    return parse_txt(content)


# --------------------------
# 测速
# --------------------------
def get_protocol(url):
    try:
        return urlparse(url).scheme.lower()
    except Exception:
        return 'unknown'


def test_rtmp(url):
    """
    RTMP/RTMPS 连通性探测。
    用 ffmpeg 拉流 1 秒，返回 0 表示连通，否则返回 None。
    返回值语义与 test_speed 统一：
      - 返回 0   => 连通合格（用 0 代表"无速度但通过"）
      - 返回 None => 不通/失败
    """
    if not HAS_FFMPEG:
        write_log(f"⚠️ 跳过 RTMP（ffmpeg 不可用）: {url}")
        return None

    try:
        result = subprocess.run(
            ['ffmpeg', '-i', url, '-t', '1', '-v', 'error', '-f', 'null', '-'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=RTMP_TIMEOUT,
            text=True,
        )
        if result.returncode == 0:
            write_log(f"✅ RTMP 连通: {url}")
            return 0
        else:
            err = (result.stderr or "").strip().splitlines()
            err_msg = err[-1][:120] if err else "未知错误"
            write_log(f"❌ RTMP 不通: {url} | {err_msg}")
            return None
    except subprocess.TimeoutExpired:
        write_log(f"⏱️ RTMP 探测超时({RTMP_TIMEOUT}s): {url}")
        return None
    except Exception as e:
        write_log(f"❌ RTMP 探测异常: {url} | {str(e)}")
        return None


def measure_http_speed(url):
    """下载测速。满 1 秒且已超过阈值时提前结束，最长不超过 SPEED_TEST_DURATION。"""
    start_time = time.time()
    with requests.Session() as session:
        response = session.get(
            url,
            stream=True,
            timeout=(3.05, SPEED_TEST_DURATION + 2),
            allow_redirects=True,
            verify=HTTPS_VERIFY,
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                                   'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'},
        )
        try:
            response.raise_for_status()
            total_bytes = 0
            data_start = time.time()
            early = False
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if chunk:
                    total_bytes += len(chunk)
                elapsed = time.time() - data_start
                if elapsed >= SPEED_TEST_DURATION:
                    break
                if elapsed >= SPEED_EARLY_SECONDS and total_bytes > 0:
                    if (total_bytes / 1024) / elapsed > SPEED_THRESHOLD:
                        early = True
                        break
            duration = max(time.time() - data_start, 0.001)
            speed = (total_bytes / 1024) / duration
            return speed, total_bytes, time.time() - start_time, early
        finally:
            response.close()


def test_speed(url):
    """
    统一测速入口：
      - HTTP/HTTPS: 返回下载速度 (KB/s)，失败 0
      - RTMP/RTMPS: 返回 0 表示连通合格，None 表示不通
    """
    protocol = get_protocol(url)

    if protocol in ('rtmp', 'rtmps'):
        return test_rtmp(url)

    if protocol not in ('http', 'https'):
        write_log(f"⚠️ 跳过非常规协议: {url}")
        return None

    try:
        speed, total_bytes, elapsed, early = measure_http_speed(url)
        if speed > SPEED_THRESHOLD:
            status = "✅ 通过阈值" + ("，提前结束" if early else "")
        else:
            status = "🚫 未达阈值"

        write_log(
            f"{status} {protocol.upper()}测速: {url}\n"
            f"   速度: {speed:.2f}KB/s | 数据量: {total_bytes / 1024:.1f}KB | "
            f"总耗时: {elapsed:.2f}s | 阈值: {SPEED_THRESHOLD}KB/s"
        )
        return speed
    except requests.exceptions.RequestException as e:
        write_log(f"❌ 测速失败: {url[:100]} | 错误: {str(e)}")
        return None
    except Exception as e:
        write_log(f"❌ 测速异常: {url[:100]} | 错误: {str(e)}")
        return None


# --------------------------
# 并发处理
# --------------------------
def is_passed(speed, protocol):
    """统一判定是否通过"""
    if speed is None:
        return False
    if protocol in ('rtmp', 'rtmps'):
        return True  # test_rtmp 返回 0 视为连通合格
    return speed > SPEED_THRESHOLD


def process_all(channels):
    """并发测速所有源"""
    total = len(channels)
    if total == 0:
        print("⚠️ 没有可处理的源")
        return []

    print(f"\n🔍 开始测速 {total} 个源（并发数: {MAX_WORKERS}，阈值: {SPEED_THRESHOLD}KB/s）")

    completed = 0
    passed = 0
    lock = threading.Lock()
    protocol_stats = {}

    def worker(ch):
        nonlocal completed, passed
        url = ch['url']
        protocol = get_protocol(url)
        speed = test_speed(url)

        with lock:
            completed += 1
            if protocol not in protocol_stats:
                protocol_stats[protocol] = {'total': 0, 'passed': 0}
            protocol_stats[protocol]['total'] += 1

            ok = is_passed(speed, protocol)
            if ok:
                passed += 1
                protocol_stats[protocol]['passed'] += 1
                passed_results.append({
                    'name': ch['name'],
                    'logo': ch.get('logo', ''),
                    'group': ch.get('group', ''),
                    'url': url,
                    'speed': speed,
                    'protocol': protocol,
                })
                mark = "✅"
            else:
                mark = "❌"

            if protocol in ('rtmp', 'rtmps'):
                speed_str = "  RTMP连通" if ok else "  RTMP不通"
            else:
                speed_str = f"{speed:>7.2f}KB/s" if speed is not None else "   失败   "

            print(f"[{completed}/{total}] {mark} 频道: {ch['name'][:20].ljust(20)} | "
                  f"速度: {speed_str} | {protocol.upper():<5} | {url[:60]}...")

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(worker, ch) for ch in channels]
        concurrent.futures.wait(futures)

    print(f"\n📊 测速结果统计:")
    print(f"   📡 总检测数: {total}")
    print(f"   ✅ 通过数: {passed}")
    print(f"   ❌ 淘汰数: {total - passed}")
    print(f"   📈 通过率: {passed / max(total, 1) * 100:.1f}%")

    print(f"\n📊 协议分布:")
    for proto, data in protocol_stats.items():
        icon = "🔒" if proto == "https" else ("📹" if proto in ('rtmp', 'rtmps') else "🌐")
        p = data['passed']
        t = data['total']
        print(f"   {icon} {proto.upper():<6}: {p}/{t} 通过 ({p / max(t, 1) * 100:.1f}%)")

    return passed_results


# --------------------------
# 输出
# --------------------------
def save_result(results):
    """保存通过的源为 TXT 格式: 频道名,url"""
    lines = []
    seen = set()
    for r in results:
        key = (r['name'], r['url'])
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"{r['name']},{r['url']}")

    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))

    print(f"\n✅ 已保存到 {OUTPUT_FILE}，共 {len(lines)} 条源")


# --------------------------
# 主流程
# --------------------------
def main():
    global HAS_FFMPEG

    print("=" * 60)
    print("🎬 IPTV 精简版测速脚本（含 RTMP 探测）")
    print("=" * 60)

    # 检查 ffmpeg
    HAS_FFMPEG = check_dependencies()

    print(f"🔧 配置:")
    print(f"   订阅地址: {SUBSCRIBE_URL}")
    print(f"   速度阈值: {SPEED_THRESHOLD}KB/s（HTTP/HTTPS）")
    print(f"   RTMP探测: {'启用' if HAS_FFMPEG else '禁用（无 ffmpeg）'}")
    print(f"   最长测速: {SPEED_TEST_DURATION}秒")
    print(f"   并发数:   {MAX_WORKERS}")
    print(f"   输出文件: {OUTPUT_FILE}")

    # 初始化日志
    with open(LOG_FILE, 'w', encoding='utf-8') as f:
        f.write(f"测速日志 {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"订阅地址: {SUBSCRIBE_URL}\n")
        f.write(f"速度阈值: {SPEED_THRESHOLD}KB/s\n")
        f.write(f"RTMP探测: {'启用' if HAS_FFMPEG else '禁用'}\n\n")

    # 1. 下载订阅源
    content = download_subscribe(SUBSCRIBE_URL)
    if not content:
        print("❌ 无订阅内容，退出")
        return

    # 2. 解析
    channels = parse_content(content)
    print(f"✅ 解析到 {len(channels)} 个源")

    if not channels:
        print("⚠️ 未解析到任何源，退出")
        return

    # 3. 并发测速
    results = process_all(channels)

    # 4. 保存结果
    save_result(results)

    print("\n" + "=" * 60)
    print("🎉 处理完成！")
    print(f"📁 结果文件: {OUTPUT_FILE}")
    print(f"📝 日志文件: {LOG_FILE}")
    print("=" * 60)


if __name__ == '__main__':
    main()
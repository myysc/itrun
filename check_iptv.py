
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
IPTV 直播源探测程序

功能：
1. 下载指定 IPTV 直播源列表
2. 保留原有频道分组
3. 多线程探测直播地址
4. 支持普通 HTTP/TS 和 HLS(m3u8)
5. 多轮探测，统计成功次数和中位速度
6. 只保留达到成功轮数要求的线路
7. 输出文件：live.txt

运行：
    python check_iptv.py

自定义：
    python check_iptv.py --rounds 3 --workers 16 --timeout 6
"""

import argparse
import concurrent.futures
import statistics
import threading
import time
import urllib.request
import urllib.parse


# ============================================================
# 基本配置
# ============================================================

SOURCE_URL = (
    "https://raw.githubusercontent.com/myysc/itrun/main/"
    "china-iptv/live-telecom.txt"
)

OUTPUT_FILE = "live.txt"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "*/*",
    "Connection": "close",
}

# 探测时最多读取的数据量
MAX_PLAYLIST_SIZE = 128 * 1024
MAX_STREAM_SIZE = 64 * 1024

# 单轮探测最长读取时间
READ_SECONDS = 2.0

# 线程安全的进度计数
progress_lock = threading.Lock()
progress_count = 0


# ============================================================
# 下载上游直播源
# ============================================================

def download_source(url):
    print("[下载] 正在获取直播源列表...")

    request = urllib.request.Request(
        url,
        headers=HEADERS
    )

    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read()

    # 自动识别编码
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            content = data.decode(encoding)
            print(f"[下载] 成功，编码：{encoding}")
            return content
        except UnicodeDecodeError:
            continue

    raise RuntimeError("直播源文件编码无法识别")


# ============================================================
# 解析直播源文件
# ============================================================

def parse_source(content):
    """
    支持格式：

    CCTV1,http://example.com/live.ts
    央视,#genre#
    """

    groups = []
    current_group = None

    for raw_line in content.splitlines():
        line = raw_line.strip()

        if not line:
            continue

        # 分组标记
        if line.endswith(",#genre#"):
            group_name = line[:-8].strip()

            current_group = {
                "name": group_name,
                "items": [],
            }

            groups.append(current_group)
            continue

        # 跳过注释
        if line.startswith("#"):
            continue

        if "," not in line:
            continue

        name, url = line.split(",", 1)

        name = name.strip()
        url = url.strip()

        if not name or not url:
            continue

        # 没有分组标记时使用默认分组
        if current_group is None:
            current_group = {
                "name": "默认频道",
                "items": [],
            }
            groups.append(current_group)

        current_group["items"].append((name, url))

    return groups


# ============================================================
# HTTP 数据读取
# ============================================================

def read_limited(response, max_size, max_seconds):
    """
    在指定时间或数据量限制内读取响应。
    """

    start = time.time()
    result = bytearray()

    while len(result) < max_size:
        if time.time() - start >= max_seconds:
            break

        size = min(8192, max_size - len(result))

        chunk = response.read(size)

        if not chunk:
            break

        result.extend(chunk)

    return bytes(result)


# ============================================================
# 单轮探测
# ============================================================

def probe_once(item, timeout=6.0):
    """
    返回：
        (name, url, MB/s)

    探测失败返回 None。
    """

    name, url = item

    try:
        request = urllib.request.Request(
            url,
            headers=HEADERS
        )

        start_time = time.time()

        with urllib.request.urlopen(
            request,
            timeout=timeout
        ) as response:

            real_url = response.geturl()

            # 读取直播流数据
            data = read_limited(
                response,
                MAX_STREAM_SIZE,
                READ_SECONDS
            )

        if not data:
            return None

        # 判断是否为 HLS 播放列表
        playlist_text = data.decode(
            "utf-8-sig",
            errors="ignore"
        ).lstrip()

        is_m3u8 = playlist_text.startswith("#EXTM3U")

        if is_m3u8:

            # 提取第一个有效分片地址
            segments = []

            for line in playlist_text.splitlines():
                line = line.strip()

                if not line or line.startswith("#"):
                    continue

                segments.append(line)

            if not segments:
                return None

            # 支持相对路径分片
            segment_url = urllib.parse.urljoin(
                real_url,
                segments[0]
            )

            segment_request = urllib.request.Request(
                segment_url,
                headers=HEADERS
            )

            segment_start = time.time()

            with urllib.request.urlopen(
                segment_request,
                timeout=timeout
            ) as segment_response:

                segment_data = read_limited(
                    segment_response,
                    MAX_STREAM_SIZE,
                    READ_SECONDS
                )

            elapsed = max(
                time.time() - segment_start,
                0.001
            )

            # 分片至少需要 1024 字节
            if len(segment_data) < 1024:
                return None

            speed = (
                len(segment_data)
                / elapsed
                / 1024
                / 1024
            )

            return name, url, speed

        else:

            # 普通 TS / HTTP 直播流
            if len(data) < 8192:
                return None

            elapsed = max(
                time.time() - start_time,
                0.001
            )

            speed = (
                len(data)
                / elapsed
                / 1024
                / 1024
            )

            return name, url, speed

    except Exception:
        return None


# ============================================================
# 多轮稳定性探测
# ============================================================

def probe_stable(item, rounds=3, timeout=6.0):
    """
    多轮探测。

    返回：
        (name, url, 成功轮数, 中位速度)

    所有轮次失败返回 None。
    """

    speeds = []

    for _ in range(rounds):

        result = probe_once(
            item,
            timeout=timeout
        )

        if result:
            speeds.append(result[2])

        time.sleep(0.2)

    if not speeds:
        return None

    median_speed = statistics.median(speeds)

    return (
        item[0],
        item[1],
        len(speeds),
        median_speed
    )


# ============================================================
# 多线程探测任务
# ============================================================

def run_probe(groups, args):
    global progress_count

    # 只在同一频道内去重，避免不同频道共用地址时丢失
    tasks = []
    group_tasks = {}

    for group_index, group in enumerate(groups):

        group_tasks[group_index] = []

        seen = set()

        for item in group["items"]:

            name, url = item

            if url in seen:
                continue

            seen.add(url)

            task_index = len(tasks)

            tasks.append((group_index, item))

            group_tasks[group_index].append(task_index)

    total = len(tasks)

    if total == 0:
        raise RuntimeError("没有找到有效直播地址")

    print()
    print(f"[探测] 直播地址总数：{total}")
    print(f"[探测] 线程数：{args.workers}")
    print(f"[探测] 探测轮数：{args.rounds}")
    print(f"[探测] 单次超时：{args.timeout} 秒")
    print()

    results = [None] * total

    progress_count = 0

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=args.workers
    ) as executor:

        future_map = {}

        for index, (_, item) in enumerate(tasks):

            future = executor.submit(
                probe_stable,
                item,
                args.rounds,
                args.timeout
            )

            future_map[future] = index

        for future in concurrent.futures.as_completed(future_map):

            index = future_map[future]

            try:
                result = future.result()
            except Exception as error:
                print(f"[异常] 探测任务失败：{error}")
                result = None

            results[index] = result

            with progress_lock:
                progress_count += 1
                current = progress_count

            if result:
                name, url, passed, speed = result

                print(
                    f"[成功] {name:<18} "
                    f"{passed}/{args.rounds} 轮 "
                    f"{speed:.2f} MB/s"
                )
            else:
                name, url = tasks[index][1]

                print(f"[失败] {name:<18} {url}")

            print(
                f"\r[进度] {current}/{total}",
                end="",
                flush=True
            )

    print()
    print()

    # 按分组整理结果
    final_groups = []

    success_count = 0

    for group_index, group in enumerate(groups):

        valid = []

        for task_index in group_tasks[group_index]:

            result = results[task_index]

            if not result:
                continue

            name, url, passed, speed = result

            # 只保留达到最低成功轮数的线路
            if passed < args.min_passes:
                continue

            valid.append(result)

        # 稳定轮数优先，速度其次
        valid.sort(
            key=lambda x: (-x[2], -x[3])
        )

        if valid:
            final_groups.append({
                "name": group["name"],
                "items": valid,
            })

            success_count += len(valid)

    return final_groups, total, success_count


# ============================================================
# 保存结果
# ============================================================

def save_result(groups, output_file):
    lines = []

    for group in groups:

        if not group["items"]:
            continue

        lines.append(
            f'{group["name"]},#genre#'
        )

        for name, url, passed, speed in group["items"]:
            lines.append(f"{name},{url}")

        lines.append("")

    content = "\n".join(lines).rstrip() + "\n"

    # UTF-8 with BOM，方便部分播放器识别中文
    with open(
        output_file,
        "w",
        encoding="utf-8-sig",
        newline="\n"
    ) as file:

        file.write(content)


# ============================================================
# 主程序
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="IPTV 直播源多轮探测程序"
    )

    parser.add_argument(
        "--url",
        default=SOURCE_URL,
        help="直播源地址"
    )

    parser.add_argument(
        "--output",
        default=OUTPUT_FILE,
        help="输出文件名"
    )

    parser.add_argument(
        "--rounds",
        type=int,
        default=3,
        help="探测轮数，默认 3"
    )

    parser.add_argument(
        "--min-passes",
        type=int,
        default=None,
        help="最少成功轮数，默认等于探测轮数"
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=16,
        help="线程数，默认 16"
    )

    parser.add_argument(
        "--timeout",
        type=float,
        default=6.0,
        help="单次请求超时时间，默认 6 秒"
    )

    args = parser.parse_args()

    if args.rounds < 1:
        parser.error("--rounds 必须大于 0")

    if args.workers < 1:
        parser.error("--workers 必须大于 0")

    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")

    if args.min_passes is None:
        args.min_passes = args.rounds

    if not 1 <= args.min_passes <= args.rounds:
        parser.error("--min-passes 必须在 1 和 rounds 之间")

    print("=" * 60)
    print("              IPTV 直播源探测验证程序")
    print("=" * 60)

    try:
        # 下载源文件
        content = download_source(args.url)

        # 解析源文件
        groups = parse_source(content)

        channel_count = sum(
            len(group["items"])
            for group in groups
        )

        if channel_count == 0:
            raise RuntimeError("源文件中没有解析到直播线路")

        print(f"[解析] 分组数量：{len(groups)}")
        print(f"[解析] 线路数量：{channel_count}")

        # 多线程探测
        final_groups, total, success_count = run_probe(
            groups,
            args
        )

        print("=" * 60)
        print(f"[统计] 参与探测：{total}")
        print(f"[统计] 成功线路：{success_count}")
        print(f"[统计] 失败或未达标：{total - success_count}")

        # 防止探测异常导致空文件覆盖
        if success_count == 0:
            print("[警告] 没有线路达到成功标准")
            print("[保护] 不写入文件，不覆盖已有 live.txt")
            return 1

        # 写入结果
        save_result(
            final_groups,
            args.output
        )

        print("=" * 60)
        print(f"[完成] 成功线路已保存：{args.output}")
        print(f"[完成] 保留频道分组：{len(final_groups)}")
        print("=" * 60)

        return 0

    except Exception as error:

        print()
        print(f"[错误] {error}")
        print("[保护] 未生成新的结果文件")

        return 1


if __name__ == "__main__":
    raise SystemExit(main())

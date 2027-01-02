#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
IPTV 直播源探测、验证及 GitHub 自动推送

运行：
    python check_iptv.py
    python check_iptv.py --push
"""

import argparse
import concurrent.futures
import statistics
import subprocess
import threading
import time
import urllib.request
import urllib.parse
import os
import sys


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

MAX_PLAYLIST_SIZE = 128 * 1024
MAX_STREAM_SIZE = 64 * 1024
READ_SECONDS = 2.0

progress_lock = threading.Lock()


# ============================================================
# 下载直播源
# ============================================================

def download_source(url):

    print("[下载] 正在获取直播源...")

    request = urllib.request.Request(
        url,
        headers=HEADERS
    )

    with urllib.request.urlopen(
        request,
        timeout=30
    ) as response:

        data = response.read()

    for encoding in ("utf-8-sig", "utf-8", "gb18030"):

        try:
            content = data.decode(encoding)
            print(f"[下载] 成功，编码：{encoding}")
            return content

        except UnicodeDecodeError:
            continue

    raise RuntimeError("无法识别直播源编码")


# ============================================================
# 解析直播源
# ============================================================

def parse_source(content):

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
                "items": []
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

        if current_group is None:

            current_group = {
                "name": "默认频道",
                "items": []
            }

            groups.append(current_group)

        current_group["items"].append((name, url))

    return groups


# ============================================================
# 限时读取 HTTP 数据
# ============================================================

def read_limited(response, max_size, max_seconds):

    start = time.time()
    result = bytearray()

    while len(result) < max_size:

        if time.time() - start >= max_seconds:
            break

        size = min(
            8192,
            max_size - len(result)
        )

        chunk = response.read(size)

        if not chunk:
            break

        result.extend(chunk)

    return bytes(result)


# ============================================================
# 获取 HTTP 响应数据
# ============================================================

def fetch_url(url, timeout, max_size):

    request = urllib.request.Request(
        url,
        headers=HEADERS
    )

    start = time.time()

    with urllib.request.urlopen(
        request,
        timeout=timeout
    ) as response:

        real_url = response.geturl()

        data = read_limited(
            response,
            max_size,
            READ_SECONDS
        )

    elapsed = max(
        time.time() - start,
        0.001
    )

    return real_url, data, elapsed


# ============================================================
# 解析 M3U8
# ============================================================

def get_first_segment(playlist, base_url):

    text = playlist.decode(
        "utf-8-sig",
        errors="ignore"
    )

    if not text.lstrip().startswith("#EXTM3U"):
        return None

    for line in text.splitlines():

        line = line.strip()

        if not line or line.startswith("#"):
            continue

        return urllib.parse.urljoin(
            base_url,
            line
        )

    return None


# ============================================================
# 单轮探测
# ============================================================

def probe_once(item, timeout=6.0):

    name, url = item

    try:

        # 首先访问直播地址
        real_url, data, elapsed = fetch_url(
            url,
            timeout,
            MAX_PLAYLIST_SIZE
        )

        if not data:
            return None

        # 判断是否为 M3U8
        text = data.decode(
            "utf-8-sig",
            errors="ignore"
        ).lstrip()

        if text.startswith("#EXTM3U"):

            current_url = real_url
            current_data = data

            # 最多处理两层播放列表，兼容主播放列表
            for _ in range(3):

                segment_url = get_first_segment(
                    current_data,
                    current_url
                )

                if not segment_url:
                    return None

                current_url, current_data, elapsed = fetch_url(
                    segment_url,
                    timeout,
                    MAX_STREAM_SIZE
                )

                current_text = current_data.decode(
                    "utf-8-sig",
                    errors="ignore"
                ).lstrip()

                # 如果还是 M3U8，则继续解析下一层
                if current_text.startswith("#EXTM3U"):
                    continue

                # 已经取得视频分片
                if len(current_data) < 1024:
                    return None

                speed = (
                    len(current_data)
                    / elapsed
                    / 1024
                    / 1024
                )

                return name, url, speed

            return None

        # 普通 HTTP / TS 直播流
        if len(data) < 8192:
            return None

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

    speeds = []

    for _ in range(rounds):

        result = probe_once(
            item,
            timeout
        )

        if result:
            speeds.append(result[2])

        time.sleep(0.2)

    if not speeds:
        return None

    return (
        item[0],
        item[1],
        len(speeds),
        statistics.median(speeds)
    )


# ============================================================
# 多线程探测
# ============================================================

def run_probe(groups, args):

    tasks = []
    group_tasks = {}

    # 同一频道内去重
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
    print(f"[探测] 总线路：{total}")
    print(f"[探测] 线程数：{args.workers}")
    print(f"[探测] 探测轮数：{args.rounds}")
    print(f"[探测] 最少成功轮数：{args.min_passes}")
    print(f"[探测] 请求超时：{args.timeout} 秒")
    print()

    results = [None] * total
    current = 0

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
                print(f"[异常] {error}")
                result = None

            results[index] = result

            with progress_lock:
                current += 1
                progress = current

            if result:

                name, url, passed, speed = result

                print(
                    f"\n[成功] {name} "
                    f"{passed}/{args.rounds}轮 "
                    f"{speed:.2f} MB/s"
                )

            else:

                name, url = tasks[index][1]

                print(f"\n[失败] {name} {url}")

            print(
                f"[进度] {progress}/{total}",
                end="",
                flush=True
            )

    print("\n")

    # 按原分组整理探测结果
    final_groups = []
    success_count = 0

    for group_index, group in enumerate(groups):

        valid = []

        for task_index in group_tasks[group_index]:

            result = results[task_index]

            if not result:
                continue

            name, url, passed, speed = result

            if passed < args.min_passes:
                continue

            valid.append(result)

        # 成功轮数优先，速度其次
        valid.sort(
            key=lambda x: (-x[2], -x[3])
        )

        if valid:

            final_groups.append({
                "name": group["name"],
                "items": valid
            })

            success_count += len(valid)

    return final_groups, total, success_count


# ============================================================
# 保存 live.txt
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

            lines.append(
                f"{name},{url}"
            )

        lines.append("")

    content = "\n".join(lines).rstrip() + "\n"

    # 先写临时文件，再替换正式文件
    temp_file = output_file + ".tmp"

    with open(
        temp_file,
        "w",
        encoding="utf-8-sig",
        newline="\n"
    ) as file:

        file.write(content)

    os.replace(
        temp_file,
        output_file
    )

    print(f"[保存] 已生成：{output_file}")


# ============================================================
# Git 命令
# ============================================================

def git_run(command):

    print("[Git]", " ".join(command))

    subprocess.run(
        command,
        check=True
    )


# ============================================================
# GitHub 自动提交和推送
# ============================================================

def git_push(output_file, branch):

    print("\n[Git] 开始提交并推送 GitHub")

    # 设置提交身份
    git_run([
        "git",
        "config",
        "user.name",
        "github-actions[bot]"
    ])

    git_run([
        "git",
        "config",
        "user.email",
        "41898282+github-actions[bot]@users.noreply.github.com"
    ])

    # 添加文件
    git_run([
        "git",
        "add",
        "--",
        output_file
    ])

    # 判断是否有文件变化
    changed = subprocess.run(
        [
            "git",
            "diff",
            "--cached",
            "--quiet"
        ],
        check=False
    )

    if changed.returncode == 0:

        print("[Git] 文件没有变化，无需提交")

        return

    if changed.returncode != 1:
        raise RuntimeError("检查 Git 文件变化失败")

    # 提交
    git_run([
        "git",
        "commit",
        "-m",
        "更新 IPTV 直播源"
    ])

    # 最多推送三次
    for attempt in range(1, 4):

        try:

            print(f"[Git] 推送尝试 {attempt}/3")

            # 同步远程仓库
            git_run([
                "git",
                "pull",
                "--rebase",
                "origin",
                branch
            ])

            # 推送
            git_run([
                "git",
                "push",
                "origin",
                f"HEAD:{branch}"
            ])

            print("[Git] 推送成功")

            return

        except subprocess.CalledProcessError as error:

            print(
                f"[Git] 第 {attempt} 次推送失败：{error}"
            )

            # 清理可能存在的 rebase 状态
            subprocess.run(
                ["git", "rebase", "--abort"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False
            )

            if attempt < 3:
                time.sleep(3)

    raise RuntimeError("GitHub 推送连续三次失败")


# ============================================================
# 主程序
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="IPTV 直播源探测验证程序"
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
        help="探测轮数"
    )

    parser.add_argument(
        "--min-passes",
        type=int,
        default=None,
        help="最少成功轮数"
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=16,
        help="线程数"
    )

    parser.add_argument(
        "--timeout",
        type=float,
        default=6.0,
        help="请求超时时间"
    )

    parser.add_argument(
        "--push",
        action="store_true",
        help="探测完成后推送 GitHub"
    )

    parser.add_argument(
        "--branch",
        default=os.environ.get(
            "GITHUB_REF_NAME",
            "main"
        ),
        help="GitHub 推送分支"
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

    if not args.branch:
        parser.error("--branch 不能为空")

    print("=" * 60)
    print("          IPTV 直播源探测验证程序")
    print("=" * 60)

    try:

        # 下载上游
        content = download_source(args.url)

        # 解析分组
        groups = parse_source(content)

        channel_count = sum(
            len(group["items"])
            for group in groups
        )

        if channel_count == 0:
            raise RuntimeError("没有解析到直播线路")

        print(f"[解析] 分组数量：{len(groups)}")
        print(f"[解析] 线路数量：{channel_count}")

        # 多线程探测
        final_groups, total, success_count = run_probe(
            groups,
            args
        )

        print("=" * 60)
        print(f"[统计] 探测线路：{total}")
        print(f"[统计] 成功线路：{success_count}")
        print(f"[统计] 未达标线路：{total - success_count}")

        # 防止空结果覆盖旧文件
        if success_count == 0:

            print("[保护] 没有线路通过探测")
            print("[保护] 不覆盖旧文件，不执行推送")

            return 1

        # 保存文件
        save_result(
            final_groups,
            args.output
        )

        # 自动推送
        if args.push:

            git_push(
                args.output,
                args.branch
            )

        print("=" * 60)
        print("[完成] 直播源更新成功")
        print(f"[完成] 文件：{args.output}")

        if args.push:
            print("[完成] GitHub 推送成功")

        print("=" * 60)

        return 0

    except Exception as error:

        print()
        print(f"[错误] {error}")
        print("[保护] 本次任务未能正常完成")

        return 1


if __name__ == "__main__":
    sys.exit(main())
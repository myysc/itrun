#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
IPTV 直播源探测、验证及 GitHub 自动推送程序

探测方式参考 update_shenma.py

功能：
1. 下载指定 IPTV 上游直播源
2. 保留原始频道分组
3. 跟随 HTTP 302 获取真实 CDN 地址
4. M3U8 下载首个视频分片验证
5. 普通 HTTP/TS 读取首包测速
6. 多轮探测，统计稳定性和中位速度
7. 稳定线路优先，部分通过线路补充
8. 全局稳定率异常时回退上游原始线路
9. 输出 live.txt
10. 支持 GitHub 自动提交和推送

运行：
    python check_iptv.py
    python check_iptv.py --push

自定义：
    python check_iptv.py --rounds 3 --workers 8 --timeout 8 --push
"""

import argparse
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import statistics
import os

from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# 基本配置
# ============================================================

SOURCE_URL = (
    "https://it.2723212.xyz/mytv/iptv/"
    "tv.txt"
)

OUTPUT_FILE = "live.txt"

UA = {
    "User-Agent": "okhttp/3.12.1"
}

# 全局稳定率低于该值时，认为探测环境可能异常
MIN_ALIVE_RATE = 0.5

# GitHub 默认分支
DEFAULT_BRANCH = "main"


# ============================================================
# 下载上游直播源
# ============================================================

def download(url, timeout=30):

    req = urllib.request.Request(
        url,
        headers=UA
    )

    raw = urllib.request.urlopen(
        req,
        timeout=timeout
    ).read()

    for enc in ("utf-8-sig", "gb18030"):

        try:
            return raw.decode(enc)

        except UnicodeDecodeError:
            continue

    return raw.decode("utf-8", "ignore")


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

        # 频道分组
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
# 神马探测方式：单轮探测
# ============================================================

def probe(item, timeout=8.0):
    """
    返回 (name, url, MB/s)
    不可用返回 None。

    探测方式：
    1. 请求直播地址
    2. 自动跟随 302
    3. 获取真实 CDN 地址
    4. M3U8 下载第一个分片
    5. 非 M3U8 采用首包探测
    """

    name, url = item

    try:

        t0 = time.time()

        with urllib.request.urlopen(
            urllib.request.Request(
                url,
                headers=UA
            ),
            timeout=timeout
        ) as r:

            # 获取 302 跳转后的真实地址
            real = r.geturl()

            buf = b""

            # 最多读取 2 秒或 128 KiB
            while (
                time.time() - t0 < 2.0
                and len(buf) < 131072
            ):

                chunk = r.read(8192)

                if not chunk:
                    break

                buf += chunk

        if not buf:
            return None

        # ====================================================
        # 普通 HTTP / TS 直播流
        # ====================================================

        if buf[:7] != b"#EXTM3U":

            dt = max(
                time.time() - t0,
                0.001
            )

            if len(buf) < 8192:
                return None

            speed = (
                len(buf)
                / dt
                / 1024
                / 1024
            )

            return name, url, speed

        # ====================================================
        # M3U8 播放列表
        # ====================================================

        segs = [
            l.strip()
            for l in buf.decode(
                "utf-8",
                "ignore"
            ).splitlines()
            if l.strip() and not l.startswith("#")
        ]

        if not segs:
            return None

        # 拼接首个分片地址
        seg = urllib.parse.urljoin(
            real,
            segs[0]
        )

        t1 = time.time()

        # 下载完整首个分片
        with urllib.request.urlopen(
            urllib.request.Request(
                seg,
                headers=UA
            ),
            timeout=timeout
        ) as sr:

            data = sr.read()

        dt = max(
            time.time() - t1,
            0.001
        )

        if len(data) < 1024:
            return None

        speed = (
            len(data)
            / dt
            / 1024
            / 1024
        )

        return name, url, speed

    except Exception:
        return None


# ============================================================
# 神马探测方式：多轮稳定性探测
# ============================================================

def probe_stable(item, rounds=3, timeout=8.0):
    """
    多轮探活：

    返回：
        (name, url, 通过轮数, 中位速率)

    一轮都没通过返回 None。
    """

    speeds = []

    for _ in range(rounds):

        r = probe(
            item,
            timeout
        )

        if r:
            speeds.append(r[2])

        time.sleep(0.2)

    if not speeds:
        return None

    speeds.sort()

    return (
        item[0],
        item[1],
        len(speeds),
        speeds[len(speeds) // 2]
    )


# ============================================================
# URL 去重
# ============================================================

def deduplicate(groups):

    result = []

    total_seen = set()

    for group in groups:

        items = []
        group_seen = set()

        for name, url in group["items"]:

            # 同一频道内去重
            if url in group_seen:
                continue

            group_seen.add(url)

            # 全局统计唯一线路
            total_seen.add(url)

            items.append((name, url))

        result.append({
            "name": group["name"],
            "items": items
        })

    return result, len(total_seen)


# ============================================================
# 多线程探测
# ============================================================

def run_probe(groups, args):

    # 创建探测任务
    tasks = []

    for group_index, group in enumerate(groups):

        for item in group["items"]:

            tasks.append((
                group_index,
                item
            ))

    total = len(tasks)

    if total == 0:
        raise RuntimeError("没有找到有效直播线路")

    print()
    print("=" * 60)
    print(f"[探测] 线路数量：{total}")
    print(f"[探测] 线程数量：{args.workers}")
    print(f"[探测] 探测轮数：{args.rounds}")
    print(f"[探测] 超时时间：{args.timeout} 秒")
    print("=" * 60)

    scored = []

    with ThreadPoolExecutor(
        max_workers=args.workers
    ) as executor:

        futures = [
            executor.submit(
                probe_stable,
                item,
                args.rounds,
                args.timeout
            )
            for _, item in tasks
        ]

        for i, future in enumerate(
            as_completed(futures),
            1
        ):

            try:

                result = future.result()

                if result:
                    scored.append(result)

            except Exception as error:

                print(f"[异常] {error}")

            if i % 20 == 0 or i == total:

                print(
                    f"[进度] {i}/{total}，"
                    f"有响应 {len(scored)} 条"
                )

    # ========================================================
    # 稳定率保护
    # ========================================================

    full = [
        r for r in scored
        if r[2] >= args.rounds
    ]

    partial = [
        r for r in scored
        if r[2] < args.rounds
    ]

    print()
    print(
        f"[探测完成] {args.rounds} 轮全通过：{len(full)} 条"
    )

    print(
        f"[探测完成] 部分通过：{len(partial)} 条"
    )

    print(
        f"[探测完成] 完全失败：{total - len(scored)} 条"
    )

    # 全部线路没有完整通过
    if not full:

        print("[保护] 没有任何线路连续全部通过")

        print("[保护] 疑似探测环境异常，放弃本次更新")

        return None

    # 全局稳定率
    alive_rate = len(full) / total

    print(
        f"[稳定率] {alive_rate:.1%}"
    )

    # 稳定率低于 50%，回退上游全部线路
    if alive_rate < MIN_ALIVE_RATE:

        print(
            f"[保护] 稳定率低于 {MIN_ALIVE_RATE:.0%}"
        )

        print(
            "[保护] 疑似探测环境异常，"
            "回退为直接采用上游全部线路"
        )

        scored = []

        for group in groups:

            for name, url in group["items"]:

                scored.append((
                    name,
                    url,
                    args.rounds,
                    0.0
                ))

        return scored

    # 稳定线路优先，部分通过线路补充
    scored = full + partial

    return scored


# ============================================================
# 整理最终频道
# ============================================================

def build_result(groups, scored):

    # 按频道名保存探测结果
    by_name = {}

    for name, url, passed, speed in scored:

        by_name.setdefault(
            name,
            []
        ).append((
            passed,
            speed,
            url
        ))

    final_groups = []

    success_count = 0

    for group in groups:

        valid = []

        # 保持上游频道出现顺序
        order_names = list(
            dict.fromkeys(
                name for name, url in group["items"]
            )
        )

        for name in order_names:

            items = sorted(
                by_name.get(name, []),
                key=lambda x: (-x[0], -x[1])
            )

            for passed, speed, url in items:

                valid.append((
                    name,
                    url
                ))

                success_count += 1

        if valid:

            final_groups.append({
                "name": group["name"],
                "items": valid
            })

    return final_groups, success_count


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

        for name, url in group["items"]:

            lines.append(
                f"{name},{url}"
            )

        lines.append("")

    if not lines:
        raise RuntimeError("最终结果为空，拒绝写入")

    content = (
        "\n".join(lines).rstrip()
        + "\n"
    )

    # 临时文件写入后原子替换
    temp_file = output_file + ".tmp"

    with open(
        temp_file,
        "w",
        encoding="utf-8-sig",
        newline="\n"
    ) as f:

        f.write(content)

    os.replace(
        temp_file,
        output_file
    )

    print(f"[保存] 已生成 {output_file}")


# ============================================================
# Git 命令
# ============================================================

def git_run(command):

    print(
        "[Git]",
        " ".join(command)
    )

    subprocess.run(
        command,
        check=True
    )


# ============================================================
# GitHub 自动推送
# ============================================================

def git_push(output_file, branch):

    print()
    print("[Git] 开始提交并推送")

    # 设置 Git 身份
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

    # 添加输出文件
    git_run([
        "git",
        "add",
        "--",
        output_file
    ])

    # 检查文件是否变化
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

        print("[Git] 内容没有变化，跳过提交")

        return True

    if changed.returncode != 1:

        raise RuntimeError("Git 状态检查失败")

    # 提交
    git_run([
        "git",
        "commit",
        "-m",
        "自动更新 IPTV 直播源"
    ])

    # 最多重试三次
    for attempt in range(1, 4):

        try:

            print(
                f"[Git] 第 {attempt}/3 次推送"
            )

            # 拉取远程更新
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

            return True

        except subprocess.CalledProcessError as error:

            print(
                f"[Git] 第 {attempt} 次失败：{error}"
            )

            # 取消未完成的 rebase
            subprocess.run(
                ["git", "rebase", "--abort"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False
            )

            if attempt < 3:
                time.sleep(5 * attempt)

    raise RuntimeError("GitHub 连续推送失败")


# ============================================================
# 主程序
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="IPTV 直播源稳定性探测程序"
    )

    parser.add_argument(
        "--url",
        default=SOURCE_URL,
        help="上游直播源地址"
    )

    parser.add_argument(
        "--output",
        default=OUTPUT_FILE,
        help="输出文件"
    )

    parser.add_argument(
        "--rounds",
        type=int,
        default=3,
        help="探测轮数，默认3"
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="线程数，默认8"
    )

    parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="请求超时，默认8秒"
    )

    parser.add_argument(
        "--push",
        action="store_true",
        help="探测完成后自动推送GitHub"
    )

    parser.add_argument(
        "--branch",
        default=os.environ.get(
            "GITHUB_REF_NAME",
            DEFAULT_BRANCH
        ),
        help="GitHub 推送分支"
    )

    args = parser.parse_args()

    if args.rounds < 1:
        parser.error("--rounds 必须大于0")

    if args.workers < 1:
        parser.error("--workers 必须大于0")

    if args.timeout <= 0:
        parser.error("--timeout 必须大于0")

    print("=" * 60)
    print("          IPTV 直播源探测验证程序")
    print("          探测核心：update_shenma")
    print("=" * 60)

    try:

        # 1. 下载上游
        content = download(args.url)

        # 2. 解析源文件
        groups = parse_source(content)

        if not groups:
            raise RuntimeError("上游没有解析到频道分组")

        original_count = sum(
            len(g["items"])
            for g in groups
        )

        if original_count == 0:
            raise RuntimeError("上游没有有效直播地址")

        print(f"[解析] 分组数量：{len(groups)}")
        print(f"[解析] 原始线路：{original_count}")

        # 3. URL 去重
        groups, unique_count = deduplicate(groups)

        print(f"[去重] 唯一线路：{unique_count}")

        # 4. 多轮探测
        scored = run_probe(
            groups,
            args
        )

        # None 表示全部稳定线路为零
        if scored is None:

            print("[保护] 本次不生成新文件")

            return 1

        # 5. 按分组整理结果
        final_groups, success_count = build_result(
            groups,
            scored
        )

        if success_count == 0:

            print("[保护] 没有可用结果")

            return 1

        # 6. 保存文件
        print()
        print("=" * 60)
        print(f"[结果] 输出线路：{success_count}")
        print(f"[结果] 输出分组：{len(final_groups)}")
        print("=" * 60)

        save_result(
            final_groups,
            args.output
        )

        # 7. GitHub 推送
        if args.push:

            git_push(
                args.output,
                args.branch
            )

        print()
        print("=" * 60)
        print("[完成] IPTV 直播源更新成功")
        print(f"[完成] 文件：{args.output}")

        if args.push:
            print("[完成] GitHub 推送成功")

        print("=" * 60)

        return 0

    except Exception as error:

        print()
        print(f"[错误] {type(error).__name__}: {error}")

        print("[保护] 本次更新失败")

        return 1


if __name__ == "__main__":
    sys.exit(main())
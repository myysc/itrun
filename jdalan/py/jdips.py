import requests
from urllib.parse import urlparse
import ipaddress
import os
import re
import random

def load_source_urls():
    """从data/url.txt文件中加载源地址列表"""
    urls = []
    file_path = os.path.join("data", "url.txt")
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    urls.append(line)
    except FileNotFoundError:
        print(f"错误：找不到文件 {file_path}")
    except Exception as e:
        print(f"读取源地址文件时出错: {str(e)}")
    return urls

def extract_region(channel_name):
    """从频道名中提取地区运营商信息，例如 '广东电信'、'湖北联通'"""
    match = re.search(r'([\u4e00-\u9fa5]{2,3}(?:电信|联通|移动|广电))', channel_name)
    if match:
        return match.group(1)
    return ""

def main():
    results = {}  # 用dict去重，key为 ip:port，value为地区运营商
    source_urls = load_source_urls()

    if not source_urls:
        print("没有可用的源地址，程序退出")
        return

    for url in source_urls:
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()

            for line in resp.text.splitlines():
                line = line.strip()
                if not line or ",http" not in line:
                    continue

                # 只处理 TS 流
                if "/tsfile/" not in line:
                    continue

                try:
                    # 分割频道名和URL
                    channel_name, url_part = line.split(",", 1)
                    channel_name = channel_name.strip()
                    url_part = url_part.strip()

                    parsed = urlparse(url_part)

                    # 提取IP和端口
                    if not parsed.port or not parsed.hostname:
                        continue

                    # 验证是否为IPv4地址
                    try:
                        ipaddress.IPv4Address(parsed.hostname)
                    except ipaddress.AddressValueError:
                        continue

                    # 保留原始IP不变
                    ip_port = f"{parsed.hostname}:{parsed.port}"

                    # 提取地区运营商信息
                    region = extract_region(channel_name)

                    # 去重：如果已存在，优先保留有地区信息的
                    if ip_port not in results or (region and not results[ip_port]):
                        results[ip_port] = region

                except Exception as e:
                    print(f"处理行时出错: {line} -> {str(e)}")

        except Exception as e:
            print(f"获取源数据失败: {url} -> {str(e)}")

    # 确保Hotel/ip/ip目录存在
    os.makedirs(os.path.join("Hotel", "ip", "ip"), exist_ok=True)

    # 随机保留最多 30 个地址
    all_keys = list(results.keys())
    if len(all_keys) > 30:
        selected_keys = random.sample(all_keys, 30)
    else:
        selected_keys = all_keys

    # 写入文件
    output_path = os.path.join("Hotel", "ip", "ip", "Hotel_ips.txt")
    with open(output_path, "w", encoding="utf-8") as f:
        for ip_port in sorted(selected_keys):
            region = results[ip_port]
            if region:
                f.write(f"{ip_port}${region}\n")
            else:
                f.write(f"{ip_port}$itao酒店源\n")

    print(f"处理完成，共找到 {len(results)} 个有效的IP地址")
    print(f"已随机选取 {len(selected_keys)} 个地址写入文件")
    print(f"结果已保存到: {output_path}")


if __name__ == "__main__":
    main()
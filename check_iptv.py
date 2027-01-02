
name: update-iptv

on:
  schedule:
    # 每天北京时间 11:10（UTC 03:10）
    - cron: '10 3 * * *'
  workflow_dispatch:

permissions:
  contents: write

concurrency:
  group: iptv4-update
  cancel-in-progress: false

jobs:
  update:
    runs-on: ubuntu-latest

    steps:
      - name: 检出代码
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: 设置 Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      - name: 探测直播源并生成 live.txt
        run: |
          python check_iptv.py \
            --rounds 3 \
            --min-passes 3 \
            --workers 16 \
            --timeout 6 \
            --output live.txt \
            --push

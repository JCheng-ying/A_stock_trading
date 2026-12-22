#!/bin/bash
# 每天的发布流程：两个股票池分开跑，各自独立地"扫描 -> 生成网页 -> 推到 GitHub"，
# 不等两个池子都扫完才一起推——股票池一比较快，跑完先推一版，股票池二慢很多
# （可能十几分钟），跑完再推第二版。GitHub Pages 会各自触发一次自动重新部署。
# 用法：./publish.sh
set -e -o pipefail
cd "$(dirname "$0")"
source .venv/bin/activate

commit_and_push() {
  # $1: 提交信息里的池子名称
  git add -A
  if git diff --cached --quiet; then
    echo "没有变化，跳过提交。"
  else
    git commit -m "更新每日数据：$1 $(date +%Y-%m-%d)"
    git push
    echo "已推送，GitHub Pages 一两分钟内会更新。"
  fi
}

# 三个股票池各自放在独立的子 shell 里跑：某一个失败（网络超时等）只影响它自己，后面的照常跑。
# 全部跑完后，只要有失败的，脚本以非0退出，并在日志末尾写明是哪个。
FAILED=""
run_pool() {
  # $1: 池子名称；$2: 执行它的函数名
  local rc
  set +e
  ( set -e; "$2" )
  rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    echo "!!!! [$1] 失败（退出码 $rc），跳过它，继续下一个。"
    FAILED="$FAILED $1"
  fi
}

pool1() {
  echo "==> [股票池一] 1/3 扫描底部首板（daily_scan.py）"
  python daily_scan.py
  echo "==> [股票池一] 2/3 核对净资产真实值，剔除不达标的（check_book_value.py，只查还没查过的股票，很快）"
  python check_book_value.py
  echo "==> [股票池一] 3/3 生成网页并推送"
  python generate_site.py
  commit_and_push "股票池一"
}

pool2() {
  echo "==> [股票池二] 1/3 扫描地量后放量突破（scan_volume_surge.py，会比较慢）"
  python scan_volume_surge.py
  echo "==> [股票池二] 2/3 核对净资产真实值，剔除不达标的（check_book_value.py，只查还没查过的股票，很快）"
  python check_book_value.py
  echo "==> [股票池二] 3/3 生成网页并推送"
  python generate_site.py
  commit_and_push "股票池二"
}

pool3() {
  # 涨停池只能回溯约两周，漏掉超过两周就补不回来，所以这一步尤其不能被别的池子拖累。
  echo "==> [股票池三] 1/2 采集题材短线数据（scan_theme.py：涨停/炸板/跌停池 + 情绪 + 龙虎榜）"
  python scan_theme.py
  echo "==> [股票池三] 2/2 生成网页并推送"
  python generate_site.py
  commit_and_push "股票池三"
}

run_pool "股票池一" pool1
run_pool "股票池二" pool2
run_pool "股票池三" pool3

if [ -n "$FAILED" ]; then
  echo "==> $(date '+%Y-%m-%d %H:%M:%S') 完成，但这些失败了：$FAILED"
  exit 1
fi
echo "==> $(date '+%Y-%m-%d %H:%M:%S') 三个股票池全部完成。"

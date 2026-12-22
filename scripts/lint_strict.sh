#!/usr/bin/env bash
# 严格检查（棘轮）：报告存量并和基线比较，数量只许减少；CI 中阻断
# （lint-strict job 无 continue-on-error），本地运行只报告不改基线。
#
#   bash scripts/lint_strict.sh            # 报告
#   bash scripts/lint_strict.sh --update   # 清理后更新基线
#
# 规则：B（bugbear：可变默认值、except 里 raise 丢失原因等）、UP（新语法）、
# SIM（可简化写法）、RUF（ruff 自带）、BLE001（宽 except，代码里已用 noqa 标注），
# 以及 pyright basic 类型检查。
#
# RUF001/002/003 在中文全角标点上误报数千条，关掉后统计才有信噪比。
#
# 工具缺失必须 fail（exit 2）：以前 ruff/pyright 不在 .venv/bin 时计数落成 0，
# 脚本报「未回退」甚至能 --update 把基线写成 0，等于门禁静默失效。
set -uo pipefail
cd "$(dirname "$0")/.."
BASELINE=scripts/.lint_baseline
RULES="B,UP,SIM,RUF,BLE001"
IGNORE="RUF001,RUF002,RUF003"
TARGETS="src tests channels capabilities"

missing=0
for tool in ruff pyright; do
  if [ ! -x ".venv/bin/$tool" ]; then
    echo "error: .venv/bin/$tool 不存在或不可执行，先装开发依赖：pip install -e '.[dev]'" >&2
    missing=1
  fi
done
if [ "$missing" -ne 0 ]; then
  exit 2
fi

ruff_out=$(.venv/bin/ruff check $TARGETS --select "$RULES" --ignore "$IGNORE" --exit-zero --output-format concise 2>/dev/null)
ruff_status=$?
if [ "$ruff_status" -ne 0 ]; then
  echo "error: ruff 运行失败（exit $ruff_status），严格检查没有真正运行" >&2
  exit 2
fi
ruff_count=$(printf '%s\n' "$ruff_out" | grep -cE '^[^ ].*:[0-9]+:[0-9]+: ' || true)
echo "ruff [$RULES]（忽略 $IGNORE）: $ruff_count 处"
.venv/bin/ruff check $TARGETS --select "$RULES" --ignore "$IGNORE" --exit-zero --statistics 2>/dev/null | head -20

# pyright 输出解析失败同样 fail，不能把「没跑成」记成 0 个错误
pyright_json=$(.venv/bin/pyright --outputjson 2>/dev/null)
pyright_count=$(printf '%s' "$pyright_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["summary"]["errorCount"])' 2>/dev/null) || {
  echo "error: pyright 未能产出可解析的 JSON 输出，严格检查没有真正运行" >&2
  exit 2
}
echo "pyright basic: $pyright_count 个错误"

if [ "${1:-}" = "--update" ]; then
  printf '%s %s\n' "$ruff_count" "$pyright_count" > "$BASELINE"
  echo "基线已更新：$(cat "$BASELINE")"
  exit 0
fi
if [ -f "$BASELINE" ]; then
  read -r base_ruff base_pyright < "$BASELINE"
  if [ "$ruff_count" -gt "$base_ruff" ] || [ "$pyright_count" -gt "$base_pyright" ]; then
    echo "回退：ruff $base_ruff -> $ruff_count，pyright $base_pyright -> $pyright_count" >&2
    exit 1
  fi
  echo "未回退（基线 ruff=$base_ruff pyright=$base_pyright）"
else
  echo "还没有基线：确认后运行 bash scripts/lint_strict.sh --update"
fi

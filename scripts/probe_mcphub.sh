#!/usr/bin/env bash
# =========================================================================
# 【功能块：MCPHub / MCPHub-lite 运行环境与挂载健康状态通用探活脚本】
# - 输入：$1 (可选，Hermes profile 名称，缺省为 default)；
#         $2 (可选，指定探测的 MCP 服务节点名，如 MCPHub-lite 或 MCPHub)；
#         $HERMES_HOME_BASE (可选环境变量，Hermes 主目录覆盖路径)；
#         $MCPHUB_SERVER_NAME (可选环境变量，目标 MCP 服务节点名)
# - 功能：严格兼容原有 `bash probe_mcphub.sh [<profile>]` 调用契约，
#         自动识别 Hermes 配置目录及 config.yaml 中的服务节点（优先匹配 MCPHub-lite，
#         并向后兼容 mcphub-lite / MCPHub / mcphub），校验网关路径、
#         最后一次启动日志报错与工具缓存新鲜度；
#         内置严格参数白名单、正则防注入与行号数字校验，杜绝命令注入与路径穿越
# - 输出：标准输出保持原始格式（含 RESULT: PASS/FAIL），退出状态码 0 或 1
# =========================================================================
# 用法: bash probe_mcphub.sh [<profile>] [<server_name>]   缺省 default，服务名自动优先探测 MCPHub-lite
# 判据：只看「当日最后一条目标服务启动记录之后」有无路径报错；历史失败只计 WARN（不参与判定）
set -u

# =========================================================================
# 【功能块 1：解析 Hermes 配置主目录、Profile 与目标服务名（含抗注入安全白名单校验）】
# - 输入：命令行参数 $1（Profile 名称）、$2（可选服务节点名）、
#         环境变量 $HERMES_HOME_BASE、$MCPHUB_SERVER_NAME
# - 功能：1. 自动获取系统用户主目录，自适应常见 Hermes 安装路径（AppData/Local/hermes、.hermes 等）；
#         2. 严格执行输入安全白名单校验（仅允许字母数字点横杠下划线，严禁 .. 路径穿越与特殊 Shell 字符注入）；
#         3. 定位 config.yaml 配置文件、mcp-stderr.log 日志文件与 mcp_schema_cache.json 缓存文件
# - 输出：HOME_DIR, CFG, LOG, SCHEMA, REQ_SERVER 变量定义
# =========================================================================
AUTO_USER_HOME="${USERPROFILE:-${HOME:-C:/Users/Timber}}"
AUTO_USER_HOME="${AUTO_USER_HOME//\\//}"

PROF="${1:-default}"

# 严格抗注入校验：阻断包含路径穿越符 (..) 或任何 Shell 元字符的非法入参
case "$PROF" in
  *..*|*[!a-zA-Z0-9_.-]*)
    echo "FAIL  非法的 Profile 名称参数（仅允许字母数字下划线且禁止路径穿越）: $PROF"
    exit 1
    ;;
esac

REQ_SERVER="${2:-${MCPHUB_SERVER_NAME:-}}"
if [ -n "$REQ_SERVER" ]; then
  case "$REQ_SERVER" in
    *..*|*[!a-zA-Z0-9_.-]*)
      echo "FAIL  非法的服务节点名称参数（仅允许字母数字下划线横杠且禁止路径穿越）: $REQ_SERVER"
      exit 1
      ;;
  esac
fi

if [ -n "${HERMES_HOME_BASE:-}" ]; then
  BASE="${HERMES_HOME_BASE//\\//}"
  # 严格抗注入校验：阻断包含路径穿越符 (..) 的非法环境变量
  case "$BASE" in
    *..*)
      echo "FAIL  非法的 HERMES_HOME_BASE 路径（禁止路径穿越）: $BASE"
      exit 1
      ;;
  esac
else
  BASE="$AUTO_USER_HOME/AppData/Local/hermes"
  for CAND_BASE in \
    "$AUTO_USER_HOME/AppData/Local/hermes" \
    "$AUTO_USER_HOME/.hermes" \
    "$AUTO_USER_HOME/AppData/Roaming/Hermes" \
    "$AUTO_USER_HOME/AppData/Roaming/hermes-desktop"
  do
    if [ "$PROF" = "default" ]; then
      CAND_CFG="$CAND_BASE/config.yaml"
    else
      CAND_CFG="$CAND_BASE/profiles/$PROF/config.yaml"
    fi
    if [ -f "$CAND_CFG" ]; then
      BASE="$CAND_BASE"
      break
    fi
  done
fi

if [ "$PROF" = "default" ]; then
  HOME_DIR="$BASE"
else
  HOME_DIR="$BASE/profiles/$PROF"
fi
CFG="$HOME_DIR/config.yaml"
LOG="$HOME_DIR/logs/mcp-stderr.log"
SCHEMA="$HOME_DIR/cache/mcp_schema_cache.json"
FAIL=0

echo "== MCPHub 探活: profile=$PROF ($HOME_DIR) =="
if [ ! -f "$CFG" ]; then
  echo "FAIL  config.yaml 不存在: $CFG"
  exit 1
fi

# =========================================================================
# 【功能块 2：自动识别目标服务节点并从 config.yaml 解析网关路径及核验有效性】
# - 输入：$CFG (config.yaml 路径)、$REQ_SERVER (用户显式指定的服务名，可为空)
# - 功能：1. 若未指定服务名，按 MCPHub-lite -> mcphub-lite -> MCPHub -> mcphub 顺序
#            自动探测 config.yaml 中存在的服务节点；
#         2. 使用基于缩进边界与精确字面量匹配的 awk 脚本提取目标节点下的网关路径
#            （兼容 Windows CRLF 换行、JSON 双引号及双反斜杠转义路径）；
#         3. 归一化路径分隔符并校验目标网关路径在文件系统中是否真实存在
# - 输出：SERVER_NAME 与提取的网关绝对路径 $GW，若不存在则打印 FAIL 并标记 FAIL=1
# =========================================================================
has_yaml_server_node() {
  awk -v target="$1" '
    {
      gsub(/\r/, "", $0)
      if ($0 ~ /^[[:space:]]*(#|$)/) next
      line = $0
      sub(/^[[:space:]]+/, "", line)
      sub(/[[:space:]]*(#.*)?$/, "", line)
      if (line == target ":") { found = 1; exit 0 }
    }
    END { exit(found ? 0 : 1) }
  ' "$CFG"
}

if [ -n "$REQ_SERVER" ]; then
  SERVER_NAME="$REQ_SERVER"
else
  SERVER_NAME=""
  for CAND_NAME in "MCPHub-lite" "mcphub-lite" "MCPHub" "mcphub"; do
    if has_yaml_server_node "$CAND_NAME"; then
      SERVER_NAME="$CAND_NAME"
      break
    fi
  done
  if [ -z "$SERVER_NAME" ]; then
    SERVER_NAME="MCPHub-lite"
  fi
fi

echo "== 目标服务节点: $SERVER_NAME =="

GW=$(awk -v target="$SERVER_NAME" '
  {
    gsub(/\r/, "", $0)
    if ($0 ~ /^[[:space:]]*(#|$)/) next
    match($0, /^[[:space:]]*/)
    indent = RLENGTH
    trimmed = substr($0, indent + 1)
    if (!in_block) {
      key_line = trimmed
      sub(/[[:space:]]*(#.*)?$/, "", key_line)
      if (key_line == target ":") {
        in_block = 1
        block_indent = indent
      }
      next
    }
    if (indent <= block_indent) {
      exit
    }
    if (trimmed ~ /^-[[:space:]]+/ && (trimmed ~ /[a-zA-Z]:/ || trimmed ~ /mcp_gateway/ || trimmed ~ /^-[[:space:]]*["'\'']?\//)) {
      val = trimmed
      sub(/^-[[:space:]]+/, "", val)
      sub(/[[:space:]]+#.*$/, "", val)
      sub(/[[:space:]]+$/, "", val)
      if ((val ~ /^".*"$/) || (val ~ /^'\''.*'\''$/)) {
        val = substr(val, 2, length(val) - 2)
      }
      gsub(/\\\\/, "\\", val)
      print val
      exit
    }
  }
' "$CFG")

# 将 Windows 反斜杠与双斜杠归一化为单正斜杠，确保 Bash 路径检测正常
GW="${GW//\\//}"
GW=$(printf '%s' "$GW" | sed -E 's#([^:])/+#\1/#g')

if [ -z "${GW:-}" ]; then
  echo "FAIL  未能从 config.yaml 解析服务节点 [$SERVER_NAME] 的网关路径"; FAIL=1
elif [ -e "$GW" ] || [ -e "$GW.py" ] || [ -d "$GW" ]; then
  echo "PASS  [$SERVER_NAME] gateway 路径存在: $GW"
else
  echo "FAIL  [$SERVER_NAME] gateway 路径不存在: $GW"; FAIL=1
fi

# =========================================================================
# 【功能块 3：检查当日最后一次目标服务启动运行状态与路径报错（含算术防注入）】
# - 输入：$LOG (mcp-stderr.log 日志路径)、$SERVER_NAME (目标服务节点名)
# - 功能：1. 使用固定字符串匹配精准提取最后一条启动记录（starting MCP server '\''$SERVER_NAME'\''）；
#         2. 强制校验提取的行号必须为纯数字，严防畸变数据触发 Bash $((...)) 算术执行注入；
#         3. 截取启动记录后 15 行日志判定当前最后一次启动状态，历史偶发错误仅记为背景 INFO
# - 输出：终端打印启动通过 PASS 或失败 FAIL，统计历史报错次数
# =========================================================================
echo "--- $SERVER_NAME 启动状态 ---"
if [ -f "$LOG" ]; then
  LAST=$(grep -nF "starting MCP server '$SERVER_NAME'" "$LOG" 2>/dev/null | tail -1 | cut -d: -f1)
  case "$LAST" in
    ""|*[!0-9]*)
      echo "WARN  日志中无有效的 $SERVER_NAME 启动记录，需靠 no-op 调用确认"
      ;;
    *)
      BLOCK=$(sed -n "${LAST},$((LAST+15))p" "$LOG")
      LASTTS=$(echo "$BLOCK" | head -1 | cut -c1-19)
      if echo "$BLOCK" | grep -Ei "No such file|找不到指定的|WinError" | grep -qi "mcphub\|mcp_gateway"; then
        echo "FAIL  [$SERVER_NAME] 最后一次启动记录（$LASTTS）后报路径错误 → 通道未起"; FAIL=1
      else
        echo "PASS  [$SERVER_NAME] 最后一次启动记录（$LASTTS）后无路径报错"
      fi
      HIST=$(grep -Ei "No such file|找不到指定的|WinError" "$LOG" 2>/dev/null | grep -ci "mcphub\|mcp_gateway" || true)
      echo "INFO  历史累计路径报错 ${HIST} 次（仅作背景，不参与判定）"
      ;;
  esac
else
  echo "WARN  未找到 mcp-stderr.log: $LOG"
fi

# =========================================================================
# 【功能块 4：工具注册缓存新鲜度检查与最终裁决输出】
# - 输入：$SCHEMA (mcp_schema_cache.json 路径) 以及累积的 $FAIL 状态
# - 功能：核对 MCP 工具模式定义缓存是否为今日更新，输出最终判据结论与退出码
# - 输出：RESULT: PASS (状态码 0) 或 RESULT: FAIL (状态码 1)
# =========================================================================
if [ -f "$SCHEMA" ]; then
  MT=$(date -r "$SCHEMA" +%Y-%m-%d 2>/dev/null || echo unknown)
  if [ "$MT" = "$(date +%Y-%m-%d)" ]; then
    echo "PASS  mcp_schema_cache.json 今日已更新（$MT）"
  else
    echo "WARN  工具注册缓存最后更新 $MT（非今日）"
  fi
fi

if [ "$FAIL" -eq 0 ]; then
  echo "RESULT: PASS（仍需一次 no-op fallback_web_search 完成端到端确认）"
else
  echo "RESULT: FAIL → 主通道不可用，回落内置 web_search 并在交付物留痕"
fi
exit "$FAIL"

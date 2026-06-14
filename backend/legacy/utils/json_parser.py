"""
统一的 AI 响应 JSON 解析工具（E2 收口）。

历史上 _safe_json 在 4 个文件里有近似实现，差异点：
  - claude_analyzer.py 有"截断兜底"（max_tokens 截断时救回 N-1 条），最完整
  - stock_recommender.py 简化版
  - stock_analysis_service.py / live_trading.py 各有简单版本

本模块把所有变体合并为单一入口 safe_json()，保留全部功能：
  1. 直接 json.loads
  2. 剥离 ```json ... ``` markdown 围栏
  3. 提取第一个完整 [ ] 数组
  4. **截断兜底**：数组没闭合时救回 depth=1 的最后一个完整对象（核心）
  5. 提取第一个完整 { } 对象
  6. 失败 → 返回 default 并打印调试日志

prefer 控制对象 vs 数组优先级：
  - "auto"（默认）：先试数组（含截断兜底）再试对象
  - "object"：先试对象再试数组（适用于纯对象返回，如个股分析、综合报告）
  - "array"：先试数组（评分/深度分析）

调用方迁移：
  - claude_analyzer._safe_json(...)        → safe_json(text, default, prefer="auto")
  - stock_recommender._safe_json(...)      → safe_json(text, default, prefer="object")
  - stock_analysis_service._parse_json...  → safe_json(text, {}, prefer="object")
  - live_trading._parse_advice(...)        → safe_json(text, default, prefer="object")
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


def _strip_markdown(text: str) -> str:
    """剥离 ```json ... ``` 围栏；找不到则只删 ``` 行。"""
    if "```" not in text:
        return text
    m = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", text, re.DOTALL)
    if m:
        return m.group(1)
    return "\n".join(
        line for line in text.split("\n")
        if not line.strip().startswith("```")
    ).strip()


def _find_balanced(text: str, open_c: str, close_c: str, start_at: int = 0) -> tuple[int, int]:
    """在 text 中找到第一个完整闭合的 open_c/close_c 区间。
    返回 (start, end) 闭区间索引；找不到返回 (-1, -1)。
    支持字符串内的转义和引号识别。"""
    idx = text.find(open_c, start_at)
    if idx < 0:
        return -1, -1
    depth = 0
    in_str = False
    escape = False
    for i in range(idx, len(text)):
        c = text[i]
        if escape:
            escape = False
            continue
        if c == "\\":
            escape = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c == open_c:
            depth += 1
        elif c == close_c:
            depth -= 1
            if depth == 0:
                return idx, i
    return idx, -1


def _try_array(text: str) -> Any:
    """尝试提取第一个完整数组；失败返回 sentinel。"""
    start, end = _find_balanced(text, "[", "]")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            pass
    return _SENTINEL


def _try_object(text: str) -> Any:
    """尝试提取第一个完整对象；失败返回 sentinel。"""
    start, end = _find_balanced(text, "{", "}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            pass
    return _SENTINEL


def _try_truncated_array(text: str) -> Any:
    """
    数组截断兜底：流式/max_tokens 截断时数组没找到闭合 ']'，
    回退到最后一个 depth==1 的 '}'（数组直接子项），补 ']' 再解析。
    评分阶段被截断时通常能救回 N-1 条已完整生成的对象。
    """
    arr_start = text.find("[")
    if arr_start < 0:
        return _SENTINEL
    depth = 0
    in_str = False
    escape = False
    last_top_obj_end = -1
    for i in range(arr_start, len(text)):
        c = text[i]
        if escape:
            escape = False
            continue
        if c == "\\":
            escape = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if c == "}" and depth == 1:
                last_top_obj_end = i
    if last_top_obj_end > arr_start:
        candidate = text[arr_start:last_top_obj_end + 1].rstrip().rstrip(",") + "]"
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, list):
                logger.warning(
                    f"safe_json: 响应被截断（原 {len(text)} 字符），"
                    f"截断兜底救回 {len(parsed)} 条"
                )
                return parsed
        except Exception:
            pass
    return _SENTINEL


def _try_truncated_object(text: str) -> Any:
    """
    对象截断兜底：当顶层对象未闭合（如 review_positions 返回的
    `{"hold_reviews":[{...},{...}, ...被截断...`），尝试在最后一个
    "顶层数组完整闭合 ']'" 或 "顶层标量字段完整结束" 处截取并补 '}'。

    思路：扫描顶层对象内所有 depth==1 状态下的安全断点：
      - depth==1 且 c==']' （顶层某个数组字段刚刚完整闭合）
      - depth==1 且 c==',' （顶层某个 key:value 对完整结束）
    取最靠后的安全断点，从对象起始到该点 + '}' 强制闭合。

    特别对持仓追踪场景有效：
      `{"hold_reviews":[{...},{...}], "reduce_re...被截断`
      → 救回 `{"hold_reviews":[{...},{...}]}`，至少 hold_reviews 能拿到。
    """
    obj_start = text.find("{")
    if obj_start < 0:
        return _SENTINEL
    depth = 0
    in_str = False
    escape = False
    last_safe_cut = -1   # 最后一个 depth==1 后跟 ']' 或 ',' 的位置
    for i in range(obj_start, len(text)):
        c = text[i]
        if escape:
            escape = False
            continue
        if c == "\\":
            escape = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            # depth 减完后==1 表示我们刚关闭了顶层对象的某个嵌套结构
            # （此时 c=='}' 关闭了 nested obj，c==']' 关闭了顶层数组字段）
            if depth == 1 and c == "]":
                last_safe_cut = i
        elif c == "," and depth == 1:
            # 顶层 key:value 对刚结束（标量值或简单对象/数组）
            # 截取到 ',' 之前（不含逗号）
            last_safe_cut = i - 1

    if last_safe_cut > obj_start:
        candidate = text[obj_start:last_safe_cut + 1].rstrip().rstrip(",") + "}"
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                logger.warning(
                    f"safe_json: 对象被截断（原 {len(text)} 字符），"
                    f"截断兜底救回 keys={list(parsed.keys())}"
                )
                return parsed
        except Exception:
            pass
    return _SENTINEL


_SENTINEL = object()


def safe_json(text: str, default: Any, prefer: str = "auto") -> Any:
    """统一 JSON 解析入口。

    Args:
        text:    AI 原始响应字符串
        default: 全部尝试失败后返回的默认值
        prefer:  "auto" / "array" / "object"
                 - auto: 先数组（含截断兜底）再对象（向后兼容 claude_analyzer 旧行为）
                 - object: 先对象再数组（个股/综合/实盘 等纯对象返回）
                 - array:  先数组再对象
    """
    if not text:
        return default
    text = _strip_markdown(text.strip())

    # 1. 直接解析
    try:
        return json.loads(text)
    except Exception:
        pass

    # 2. 按优先级尝试
    order = {
        "auto":   ("array_with_fallback", "object_with_fallback"),
        "array":  ("array_with_fallback", "object_with_fallback"),
        "object": ("object_with_fallback", "array_with_fallback"),
    }.get(prefer, ("array_with_fallback", "object_with_fallback"))

    for step in order:
        if step == "array_with_fallback":
            r = _try_array(text)
            if r is not _SENTINEL:
                return r
            r = _try_truncated_array(text)
            if r is not _SENTINEL:
                return r
        elif step == "object_with_fallback":
            r = _try_object(text)
            if r is not _SENTINEL:
                return r
            r = _try_truncated_object(text)
            if r is not _SENTINEL:
                return r
        elif step == "object":  # 兼容老调用
            r = _try_object(text)
            if r is not _SENTINEL:
                return r

    logger.warning(f"safe_json: 所有解析方式均失败，前300字: {text[:300]}")
    return default

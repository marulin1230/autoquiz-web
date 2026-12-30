"""共享小工具：文本归一化、OCR 行结构、行分组。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

def _build_trans() -> dict:
    """构建全角 -> 半角 的字符映射表（用于归一化，降低 OCR 干扰）。"""
    mapping: dict[str, str] = {}
    # 全角 ASCII（FF01-FF5E）对应半角 0x21-0x7E
    for code in range(0xFF01, 0xFF5F):
        mapping[chr(code)] = chr(code - 0xFEE0)
    # 常用全角/全形标点与空格
    mapping.update({
        "\u3000": " ",        # 全角空格
        "\u3002": ".", "\uff0c": ",", "\uff1b": ";", "\uff1a": ":",
        "\u3001": ",", "\u300a": "<", "\u300b": ">", "\u3008": "<", "\u3009": ">",
        "\u300c": '"', "\u300d": '"', "\u300e": '"', "\u300f": '"',
        "\u2014": "-", "\u2013": "-", "\u2018": "'", "\u2019": "'",
        "\u201c": '"', "\u201d": '"', "\u2026": "...",
    })
    return mapping


_TRANS = _build_trans()


def normalize_text(s: str) -> str:
    """归一化：去空白、全角转半角、去所有标点/符号，保留中英文与数字。"""
    if not s:
        return ""
    s = s.strip()
    s = s.translate(_TRANS)
    # 去掉除中英文、数字外的字符（下划线保留，用于填空识别）
    s = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]", "", s)
    return s.lower()


# ---- 答案字母化 ----------------------------------------------------------
# 判断题在平台上有两种渲染：A./B. 选项，或直接「正确 / 错误」两个按钮。
# 题库里因此会混进「正确」「错误」这种文字答案，而扩展只会按 A-J 点选 ——
# 拿不到字母就一个选项都不会点。统一在这里折算成字母。
_JUDGE_TRUE = {"正确", "对", "是", "√", "✓", "T", "TRUE", "YES", "Y"}
_JUDGE_FALSE = {"错误", "错", "否", "×", "✗", "X", "F", "FALSE", "NO", "N"}


def answer_to_letters(answer: str, options: dict | None = None, qtype: str = "") -> str:
    """把答案规范成选项字母串（如 "B"、"AC"）。

    - 已经是纯字母：原样返回（只保留 A-J，去重保序）
    - 「正确 / 错误 / 对 / 错 / √ / ×」这类文字：按 options 里哪个选项的文字就是它来确定字母；
      options 缺失时按惯例 A=正确、B=错误
    - 其他脏答案：尽量抽出其中的 A-J
    """
    raw = str(answer or "").strip()
    if not raw:
        return ""
    opts = {str(k).upper(): str(v) for k, v in (options or {}).items()}
    letters = "".join(dict.fromkeys(ch for ch in raw.upper() if "A" <= ch <= "J"))

    # 纯 ASCII 的字母答案（题库里 99.9% 是这种），只保留选项里真实存在的字母
    if letters and raw.isascii():
        if not opts:
            return letters
        keep = "".join(ch for ch in letters if ch in opts)
        return keep or letters

    t = raw.replace(" ", "").replace("　", "").upper()
    want_true = t in _JUDGE_TRUE or "正确" in t or t.startswith("对")
    want_false = t in _JUDGE_FALSE or "错误" in t or t.startswith("错")
    if want_true or want_false:
        target = "正确" if want_true else "错误"
        for L, v in opts.items():
            if target in str(v):
                return L
        # 选项里没有对应文字：按惯例 A=正确 / B=错误（字母必须真的存在）
        if want_true and (not opts or "A" in opts):
            return "A"
        if want_false and (not opts or "B" in opts):
            return "B"
        return ""
    # 剩下的（「答案：B」之类）就抽字母
    if opts:
        letters = "".join(ch for ch in letters if ch in opts)
    return letters


@dataclass
class OCRLine:
    """一行 OCR 结果。box 为四边形四点坐标 [[x0,y0],[x1,y1],[x2,y2],[x3,y3]]。"""
    text: str
    box: list = field(default_factory=list)
    conf: float = 0.0

    @property
    def cx(self) -> float:
        if len(self.box) < 4:
            return 0.0
        xs = [p[0] for p in self.box]
        return sum(xs) / len(xs)

    @property
    def cy(self) -> float:
        if len(self.box) < 4:
            return 0.0
        ys = [p[1] for p in self.box]
        return sum(ys) / len(ys)

    @property
    def top(self) -> float:
        if not self.box:
            return 0.0
        return min(p[1] for p in self.box)

    @property
    def bottom(self) -> float:
        if not self.box:
            return 0.0
        return max(p[1] for p in self.box)

    @property
    def left(self) -> float:
        if not self.box:
            return 0.0
        return min(p[0] for p in self.box)


def group_lines_into_rows(lines: list[OCRLine], y_tol: float = 14.0) -> list[list[OCRLine]]:
    """把同一条水平线上的 OCR 行归为一组，返回按自上而下、组内按左到右排序的行列表。"""
    if not lines:
        return []
    order = sorted(lines, key=lambda l: l.cy)
    rows: list[list[OCRLine]] = []
    for ln in order:
        placed = False
        for row in rows:
            anchor = row[0].cy
            if abs(ln.cy - anchor) <= y_tol:
                row.append(ln)
                placed = True
                break
        if not placed:
            rows.append([ln])
    # 组内按 x 排序，组间按 top 排序
    for row in rows:
        row.sort(key=lambda l: l.left)
    rows.sort(key=lambda r: min(l.top for l in r))
    return rows


def join_row_text(row: list[OCRLine]) -> str:
    """把一行里的多个 OCR 片段按 x 顺序拼接成一个字符串。"""
    if not row:
        return ""
    row_sorted = sorted(row, key=lambda l: l.left)
    parts = [l.text for l in row_sorted]
    return "".join(parts)


def box_center_to_xy(box: list, img_w: int, img_h: int) -> tuple[int, int]:
    """把 OCR 文本框中心换算成归一化屏幕坐标（0-1），供后续点击/定位用。"""
    if len(box) < 4:
        return (0, 0)
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    cx = sum(xs) / len(xs) / img_w
    cy = sum(ys) / len(ys) / img_h
    return (round(cx, 4), round(cy, 4))

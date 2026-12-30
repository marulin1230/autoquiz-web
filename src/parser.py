"""题目解析器：把 OCR 行结果解析成结构化题目（题干、选项、题型）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .utils import OCRLine, group_lines_into_rows, join_row_text, normalize_text

# 选项标签识别：A. / A、 / A: / (A) / A） 等
# 关键：字母后必须紧跟一个分隔符（. 、 ： 或右括号），避免把 “javascript:;” 这类当成选项
_OPTION_LABEL_RE = re.compile(
    r"^\s*[\(（]?\s*([A-Ja-j])\s*(?:[\)）]\s*|[\.、:：〕】\-]\s*)"
)
_HEADING_SINGLE_RE = re.compile(r"单选|单项|single.?choice", re.I)
_HEADING_MULTI_RE = re.compile(r"多选|多项|multiple", re.I)
_HEADING_JUDGE_RE = re.compile(r"判断|对错|true.?false|判断题", re.I)
_JUDGE_OPTION_RE = re.compile(r"^(正确|错误|对|错|√|×|T|F|是|否)$", re.I)
_FILL_STEM_RE = re.compile(r"__+|（\s*）+|_+\s*$")
_JUDGE_TOKENS = ("正确", "错误", "对", "错", "√", "×")


@dataclass
class ParsedQuestion:
    stem: str = ""
    type: str = "single"           # single | multi | judge | fill | unknown
    options: dict = field(default_factory=dict)   # {'A': '北京', ...}
    option_labels: list = field(default_factory=list)
    confidence: float = 0.0
    heading: str = ""
    unknown_lines: list = field(default_factory=list)
    normalized_stem: str = ""

    def __post_init__(self):
        self.normalized_stem = normalize_text(self.stem)


def _detect_option(label: str, text: str, options: dict, opt_order: list) -> bool:
    """判断是否把 (label, text) 作为选项写入。"""
    clean = text.strip()
    if not clean:
        return False
    # 若文本就是"正确/错误"类，也归为选项（判断题）
    options[label] = clean
    if label not in opt_order:
        opt_order.append(label)
    return True


def _looks_like_option(line_text: str) -> tuple[str, str] | None:
    """匹配选项行，返回 (标签, 选项文本)，否则 None。"""
    m = _OPTION_LABEL_RE.match(line_text)
    if not m:
        return None
    label = m.group(1).upper()
    rest = line_text[m.end():].strip()
    if not rest:
        return None
    # 过滤掉形如 "A.答案说明" 里其实不是选项的情况——这里宽松一些
    return label, rest


def _classify(stem: str, options: dict, option_labels: list) -> str:
    heading = ""
    if _HEADING_SINGLE_RE.search(stem):
        heading = "single"
    elif _HEADING_MULTI_RE.search(stem):
        heading = "multi"
    elif _HEADING_JUDGE_RE.search(stem):
        heading = "judge"

    # 判断题型：选项内容形如 正确/错误 或 对/错
    vals = [v.strip() for v in options.values()]
    judge_vals = all(re.match(_JUDGE_OPTION_RE, v) for v in vals) if vals else False
    if judge_vals and not heading:
        heading = "judge"
    if heading:
        return heading
    # 填空特征
    if _FILL_STEM_RE.search(stem) and not options:
        return "fill"
    if len(option_labels) >= 2:
        return "single"
    return "unknown"


_CONTROL_RE = re.compile(
    r"^(确定|提交|提交答案|确认|下一题|上一题|完成|重新作答|查看解析|返回|跳过|记不清|不会)", re.I
)
_NOISE_RE = re.compile(r"^javascript|^http[s]?://", re.I)
# 题型/题干特征词：用于从一堆行里挑出真正的题干（忽略页面标题/导航）
_STRUCT_RE = re.compile(
    r"单选|多选|判断|填空|下列|关于|是指|指的是|包括|（）|____|___|正确|错误|说法|"
    r"不对|不正确|属于|不属于|原因|特点|原则|方式|方法|以上|_+",
    re.I,
)
# 私用区/图标字符（如 MiUI 的 \ue643）
_ICON_RE = re.compile(r"[\ue000-\uf8ff]+")
_PURE_NUM_RE = re.compile(r"^[0-9一二三四五六七八九十]+[\.、．]?$")


def _clean_stem_rows(rows: list[str]) -> list[str]:
    """过滤题干候选：去 JS/URL、按钮词、图标字符、纯题号行；并优先取含题型标记的行。"""
    filtered: list[str] = []
    for r in rows:
        t = r.strip()
        if not t:
            continue
        if _NOISE_RE.search(t):
            continue
        if _CONTROL_RE.match(t.strip("：:。 ")):
            continue
        t = _ICON_RE.sub("", t).strip()
        if not t:
            continue
        if _PURE_NUM_RE.match(t):
            continue
        filtered.append(t)
    # 若存在带题型/题干特征词的行，只保留这些行（去掉页面标题、导航等）
    marked = [t for t in filtered if _STRUCT_RE.search(t)]
    if marked:
        return marked
    return filtered


def _merge_label_rows(row_texts: list[str]) -> list[str]:
    """把“只有一个选项标签”的行（如 'A.'）与下一行文字合并，避免长选项换行导致丢选项。"""
    label_only = re.compile(r"^\s*[\(（]?[A-Ja-j][\)）]?\s*[\.、:：]\s*$")
    out: list[str] = []
    i = 0
    while i < len(row_texts):
        t = row_texts[i]
        if label_only.match(t.strip()) and i + 1 < len(row_texts):
            out.append(t.strip() + row_texts[i + 1].strip())
            i += 2
        else:
            out.append(t)
            i += 1
    return out


def parse(lines: list[OCRLine], lang: str = "ch", verbose: bool = True) -> ParsedQuestion:
    """把 OCR 行解析为题目的结构化表示。"""
    rows = group_lines_into_rows(list(lines), y_tol=45)
    row_texts: list[str] = [join_row_text(r) for r in rows]
    row_texts = _merge_label_rows(row_texts)

    # 去掉过短/像标题栏的行，优先找选项
    options: dict = {}
    opt_order: list = []
    first_opt_row_idx: int | None = None
    stem_rows: list[str] = []

    for i, txt in enumerate(row_texts):
        t = txt.strip()
        if not t:
            continue
        hit = _looks_like_option(t)
        if hit:
            label, opt_text = hit
            if _detect_option(label, opt_text, options, opt_order):
                if first_opt_row_idx is None:
                    first_opt_row_idx = i
                continue
        # 非选项行：只在第一个选项出现之前收集，作为题干区；
        # 选项之后的行（如“确定”按钮、页面说明）不再并入题干。
        if first_opt_row_idx is None:
            stem_rows.append(t)

    # 题干 = 选项之前 除去噪声/题号前缀后的主要文本
    stem_parts = _clean_stem_rows(stem_rows)
    heading = ""
    for t in stem_parts:
        if _HEADING_SINGLE_RE.search(t):
            heading = "single"
        elif _HEADING_MULTI_RE.search(t):
            heading = "multi"
    stem = " ".join(stem_parts).strip()

    qtype = _classify(stem, options, opt_order)
    parsed = ParsedQuestion(stem=stem, type=qtype, options=options,
                            option_labels=opt_order, heading=heading,
                            unknown_lines=[t for t in row_texts if t.strip()])
    return parsed

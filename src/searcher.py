"""联网搜题：题库未命中时调用。

优先使用第三方搜题 API（结构化、稳定）。"
未配置 API 时退化为搜索引擎抓取（实验性、需自定义解析）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import ssl
import tempfile
from dataclasses import dataclass, field

import requests

from .parser import ParsedQuestion
from .utils import normalize_text

log = logging.getLogger("autoquiz.search")


@dataclass
class SearchResult:
    answer: str
    source: str = "search"
    confidence: float = 0.0
    raw: str = ""


class SearchError(RuntimeError):
    pass


# ---- TLS：兼容被本地安全软件改写的证书链 ----
_CA_BUNDLE_STATE = {"checked": False, "path": ""}


def _windows_ca_bundle() -> str:
    """返回「certifi + 本机 Windows 根证书」合成的 CA 包路径；失败返回空串。

    背景：装了带 HTTPS 扫描的安全软件（如卡巴斯基）后，TLS 证书链里会多一张
    「只被系统信任、certifi 不认识」的根证书，requests 于是报
    self-signed certificate in certificate chain。用系统根证书兜底重试，
    既不关闭证书校验，也不影响没装这类软件的机器。
    """
    if _CA_BUNDLE_STATE["checked"]:
        return _CA_BUNDLE_STATE["path"]
    _CA_BUNDLE_STATE["checked"] = True
    try:
        chunks = []
        try:
            import certifi
            with open(certifi.where(), "r", encoding="ascii", errors="ignore") as f:
                chunks.append(f.read())
        except Exception:
            pass
        try:
            enum_certs = getattr(ssl, "enum_certificates", None)   # 仅 Windows 提供
            if enum_certs:
                for store in ("ROOT", "CA"):
                    for der, enc, _trust in enum_certs(store):
                        if enc == "x509_asn":
                            chunks.append(ssl.DER_cert_to_PEM_cert(der))
        except Exception:
            pass
        if not chunks:
            return ""
        out = os.path.join(tempfile.gettempdir(), "autoquiz_ca_bundle.pem")
        with open(out, "w", encoding="ascii", errors="replace") as f:
            f.write("\n".join(chunks))
        _CA_BUNDLE_STATE["path"] = out
    except Exception as e:            # 任何一步失败都退回默认校验
        log.debug("合成系统 CA 包失败：%s", e)
    return _CA_BUNDLE_STATE["path"]


# ---- 答案候选解析辅助 ----
_ANSWER_PATTERN = re.compile(
    r"(?:答案|正确答案|参考答案|Ans[w]?er)?\s*[:：]?\s*"
    r"([A-Ja-j](?:\s*[、],|[,/]\s*[A-Ja-j])*)\b",
    re.I,
)
_OPTION_TEXT_TO_LETTER = {}


def _extract_answer_from_text(text: str) -> str:
    """从一段文本里粗提取"答案字母"。找不到则返回空。"""
    m = _ANSWER_PATTERN.search(text or "")
    if m:
        letters = re.findall(r"[A-Ja-j]", m.group(1))
        return "".join([ch.upper() for ch in letters])
    return ""


class BaseSearcher:
    def search(self, question: ParsedQuestion) -> SearchResult:  # pragma: no cover
        raise NotImplementedError


class MockSearcher(BaseSearcher):
    """测试用：根据题干关键字返回固定答案。"""

    def search(self, question: ParsedQuestion) -> SearchResult:
        stem = question.stem
        if "首都" in stem:
            return SearchResult(answer="A", source="mock", confidence=0.9,
                                raw="mock: 中国的首都是北京 -> A")
        if "最大" in stem:
            return SearchResult(answer="B", source="mock", confidence=0.9,
                                raw="mock: 判断题错误 -> B")
        return SearchResult(answer="A", source="mock", confidence=0.5,
                            raw="mock fallback")


class SearchAPISearcher(BaseSearcher):
    """调用第三方搜题 API：POST JSON {"q": stem}，期望返回 {"answer": "A"} 或 {"answer":"正确答案文字"}。"""

    def __init__(self, api_url: str, api_key: str = "", timeout: int = 10):
        if not api_url:
            raise SearchError("search.mode=api 但未配置 search.api_url")
        self.api_url = api_url
        self.api_key = api_key
        self.timeout = timeout

    def search(self, question: ParsedQuestion) -> SearchResult:
        payload = {"q": question.stem, "options": question.options}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            resp = requests.post(self.api_url, json=payload, headers=headers,
                                 timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            raise SearchError(f"搜题 API 调用失败: {e}") from e
        answer = str(data.get("answer", "")).strip()
        if not answer and "result" in data:
            answer = str(data["result"]).strip()
        return SearchResult(answer=answer, source="api", confidence=0.6,
                            raw=json.dumps(data, ensure_ascii=False))


class WebSearchSearcher(BaseSearcher):
    """实验性：把题干丢给搜索引擎，从结果里抽答案。稳定性一般，建议配合 API 使用。"""

    def __init__(self, engine: str = "bing", timeout: int = 10, max_results: int = 3):
        self.engine = engine
        self.timeout = timeout
        self.max_results = max_results
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
        })

    def _query_url(self, q: str) -> str:
        q = q.strip()
        if self.engine == "google":
            return f"https://www.google.com/search?q={requests.utils.quote(q)}"
        if self.engine == "baidu":
            return f"https://www.baidu.com/s?wd={requests.utils.quote(q)}"
        return f"https://www.bing.com/search?q={requests.utils.quote(q)}"

    def search(self, question: ParsedQuestion) -> SearchResult:
        from html import unescape
        import re as _re

        url = self._query_url(question.stem + " 答案")
        try:
            resp = self._session.get(url, timeout=self.timeout)
            html = resp.text
        except Exception as e:
            raise SearchError(f"搜索引擎抓取失败: {e}") from e
        # 粗提取答案字母
        text = _re.sub(r"<[^>]+>", " ", html)
        text = _re.sub(r"\s+", " ", unescape(text))
        answer = _extract_answer_from_text(text)
        return SearchResult(answer=answer, source=f"web:{self.engine}",
                            confidence=0.35 if answer else 0.0, raw=text[:4000])


class AISearcher(BaseSearcher):
    """用 LLM（OpenAI 兼容 chat/completions）回答题目。适合拼装题库未覆盖的题。

    DeepSeek 默认配置：base_url=https://api.deepseek.com, model=deepseek-chat
    也兼容 Kimi/智谱/通义/OpenRouter 等 OpenAI 兼容接口。
    """

    SYSTEM_PROMPT = (
        "你是一名中文答题助手。根据题干、题型与选项，判断正确答案。\n"
        "请只输出一行，格式严格为：答案：X\n"
        "其中 X 是正确选项字母：单选如“A”，多选如“ABD”，按字母顺序。\n"
        "除这一行外，不要输出任何解释、题目复述、标点或多余文字。"
    )

    def __init__(self, base_url: str, api_key: str, model: str = "deepseek-chat",
                 timeout: int = 30, temperature: float = 0.2, max_tokens: int = 512,
                 confidence: float = 0.86):
        if not base_url:
            raise SearchError("search.mode=ai 但未配置 search.ai.base_url")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.confidence = confidence
        self._session = requests.Session()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._session.headers.update(headers)

    def _build_prompt(self, q: ParsedQuestion) -> str:
        lines = [f"题干：{q.stem}", f"题型：{q.type}"]
        if q.options:
            lines.append("选项：")
            for lab, txt in q.options.items():
                lines.append(f"{lab}. {txt}")
        lines.append("")
        lines.append("正确答案的选项字母：")
        return "\n".join(lines)

    def _post(self, payload: dict):
        """发请求；遇到证书链校验失败时用系统根证书重试一次。"""
        url = self.base_url + "/chat/completions"
        try:
            return self._session.post(url, json=payload, timeout=self.timeout)
        except requests.exceptions.SSLError:
            bundle = _windows_ca_bundle()
            if not bundle:
                raise
            log.warning("TLS 证书链被本地安全软件改写，改用系统根证书重试一次。")
            self._session.verify = bundle
            return self._session.post(url, json=payload, timeout=self.timeout)

    def search(self, question: ParsedQuestion) -> SearchResult:
        if not self.api_key:
            raise SearchError("未配置 AI api_key（在 config.yaml 的 search.ai.api_key 中填入你的 DeepSeek Key）。")
        url = self.base_url + "/chat/completions"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": self._build_prompt(question)},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        try:
            resp = self._post(payload)
            resp.raise_for_status()
            data = resp.json()
            content = (data["choices"][0]["message"]["content"] or "").strip()
        except SearchError:
            raise
        except Exception as e:
            raise SearchError(f"AI 答题调用失败: {e}") from e
        if not content:
            raise SearchError("AI 返回为空。")
        answer = _letters_from_ai(content, question)
        return SearchResult(answer=answer, source="ai", confidence=self.confidence, raw=content)


def _letters_from_ai(content: str, question: ParsedQuestion) -> str:
    """从 AI 回答里稳健地提取合法选项字母，避免被解释文字里的字母误导。

    优先“答案：X”行；其次首行/独立字母 token；最后才全文兜底。
    """
    content = (content or "").strip()
    valid = set(question.options.keys())
    # 关键：调用方可能没提供选项（例如只把题干交给 /api/answer 的场景）。
    # 此时 valid 是空集，会把 AI 明确给出的"答案：A"也过滤成空。
    # 没有选项信息时退回 A-J 全集——AI 的明确答案行仍然可靠。
    if not valid:
        valid = set("ABCDEFGHIJ")

    def ok(seg: str) -> str:
        letters = [ch for ch in seg.upper() if ch in valid]
        return "".join(sorted(set(letters)))

    # 1) "答案：X" 行
    m = re.search(r"答案\s*[:：]?\s*([A-Ja-j][A-Ja-j\s,、/]*)", content, re.I)
    if m:
        r = ok(m.group(1))
        if r:
            return r
    # 2) 首行 / 独立字母 token
    for line in content.splitlines():
        line = line.strip()
        m2 = re.fullmatch(r"[A-Ja-j]{1,6}(?:\s*,?\s*[A-Ja-j])*", line)
        if not m2:
            m2 = re.match(r"^\s*[A-Ja-j]{1,6}\b", line)
        if m2:
            r = ok(m2.group(0))
            if r:
                return r
    # 3) 全文兜底（只取合法选项字母）
    return ok(content)


def build_searcher(cfg: dict):
    mode = (cfg.get("mode") or "api").lower()
    if mode == "mock":
        return MockSearcher()
    if mode == "ai":
        ai = cfg.get("ai", {}) or {}
        return AISearcher(base_url=ai.get("base_url", "https://api.deepseek.com"),
                          api_key=ai.get("api_key", ""),
                          model=ai.get("model", "deepseek-chat"),
                          timeout=ai.get("timeout", 30),
                          temperature=ai.get("temperature", 0.2),
                          max_tokens=ai.get("max_tokens", 512),
                          confidence=ai.get("confidence", 0.86))
    if mode == "web":
        return WebSearchSearcher(timeout=cfg.get("timeout", 10),
                                 max_results=cfg.get("max_results", 3))
    # api 优先；若未配置 api_url 自动降级到 web
    if cfg.get("api_url"):
        return SearchAPISearcher(api_url=cfg["api_url"], api_key=cfg.get("api_key", ""),
                                 timeout=cfg.get("timeout", 10))
    log.warning("未配置 search.api_url，退化为搜索引擎抓取（web）。")
    return WebSearchSearcher(timeout=cfg.get("timeout", 10))

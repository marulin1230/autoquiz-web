"""autoquiz 本地服务：为浏览器插件提供「题库匹配 + DeepSeek 搜题」接口，并内置深色科技 UI。

运行：  python server.py  [端口，默认 8765]
API：
  GET  /api/answer?q=题干&opts={"A":"..","B":".."}&type=single  -> {answer, source, confidence, match_id}
  POST /api/feedback {q,truth,mine,given,source,match_id,qtype,correct} -> 记日志+纠错+回存
  GET  /api/stats    -> 题库统计
  GET  /api/recent   -> 最近答题记录
  GET  /api/wrong    -> 错题列表
  GET  /api/settings / POST /api/settings -> 搜题开关
  GET  /             -> 网页 UI
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
import urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_HERE = Path(__file__).resolve().parent          # 脚本模式 = <包>/webapp；打包后 = 解压临时目录
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(_HERE.parent))        # 让 `from src import ...` 可用（打包后无需，模块已内置）

from src import config as cfg_mod  # noqa: E402
from src.bank import QuestionBank  # noqa: E402
from src.searcher import build_searcher  # noqa: E402
from src.parser import ParsedQuestion  # noqa: E402
from src.utils import normalize_text, answer_to_letters  # noqa: E402

# PROJ = 可写根：脚本模式=项目根，打包后=exe 所在目录。
# config.yaml / question_bank.db / answer_log.jsonl 都在这里。
PROJ = cfg_mod.resolve_root()
# BUNDLE = 只读资源根：脚本模式=项目根，打包后=PyInstaller 解压目录。
BUNDLE = cfg_mod._bundle_dir()


def _find(rel: str) -> Path:
    """在若干候选位置里定位只读资源（兼容脚本与打包两种布局）。"""
    for base in (BUNDLE, _HERE, PROJ, _HERE.parent):
        p = base / rel
        if p.exists():
            return p
    return PROJ / rel


class App:
    def __init__(self, port: int = 8765):
        self.port = port
        self.cfg = cfg_mod.load_config()
        self.bank = QuestionBank(
            cfg_mod.resolve_path(self.cfg, "bank.db_path", "data/question_bank.db"),
            match_threshold=self.cfg["bank"]["match_threshold"],
        )
        self.searcher = build_searcher(self.cfg.get("search", {}))
        self.search_enabled = bool(self.cfg.get("search", {}).get("enabled", True))
        # 练习页题库未命中时是否自动选 A 看答案（默认关；在网页端设置里开关）
        self.harvest_on_miss = bool(self.cfg.get("practice", {}).get("harvest_on_miss", False))
        self.logs: list[dict] = []
        self._lock = threading.Lock()
        self.log("服务启动", f"端口 {port}，题库 {self.bank.count()} 条")

    def log(self, kind: str, msg: str):
        with self._lock:
            self.logs.append({"t": time.strftime("%H:%M:%S"), "kind": kind, "msg": msg})
            self.logs = self.logs[-200:]

    # ---- 核心：给答案 ----
    def answer(self, stem: str, opts: dict, qtype: str = "unknown") -> dict:
        stem = (stem or "").strip()
        if not stem:
            return {"answer": "", "source": "none", "confidence": 0.0, "error": "空题干",
                    "harvest": self.harvest_on_miss}
        # 1) 题库匹配
        m = self.bank.best_match(stem, opts)
        if m and m.answer:
            # 判断题库里可能存的是「正确 / 错误」文字（平台渲染差异导致），
            # 扩展只会按 A-J 点选，所以出口统一折算成字母
            ans = answer_to_letters(m.answer, opts, qtype) or m.answer
            if ans != m.answer:
                self.bank.update_answer(m, ans, source="normalize")
                self.log("答案归一", f"{m.answer} -> {ans}  题干 {stem[:24]}")
            self.log("题库命中", f"{ans}  得分 {m.score:.2f}  题干 {stem[:24]}")
            # 带上 match_id：反馈回来答错时才知道该改哪一条
            return {"answer": ans, "source": "bank", "confidence": round(m.score, 3),
                    "match_id": m.id, "harvest": self.harvest_on_miss}
        # 2) DeepSeek 搜题
        if not self.search_enabled:
            self.log("搜题关闭", f"未命中且搜题已关：{stem[:24]}")
            return {"answer": "", "source": "none", "confidence": 0.0, "match_id": 0,
                    "harvest": self.harvest_on_miss}
        q = ParsedQuestion(stem=stem, type=qtype, options=opts, option_labels=list(opts.keys()))
        q.normalized_stem = normalize_text(stem)
        try:
            r = self.searcher.search(q)
            ans = answer_to_letters(r.answer, opts, qtype) or r.answer
            self.log("AI 搜题", f"{ans or '(无)'}  来源 {r.source}  题干 {stem[:24]}")
            return {"answer": ans, "source": r.source, "confidence": round(r.confidence, 3),
                    "match_id": 0, "harvest": self.harvest_on_miss}
        except Exception as e:
            self.log("搜题失败", str(e)[:80])
            return {"answer": "", "source": "error", "confidence": 0.0, "match_id": 0,
                    "error": str(e)[:120], "harvest": self.harvest_on_miss}

    # ---- 反馈：记录答题日志 + 答错自动纠错 + AI 答案回存 ----
    def feedback(self, d: dict) -> dict:
        stem = (d.get("q") or "").strip()
        truth = (d.get("truth") or "").strip()      # 平台显示的「正确答案」
        mine = (d.get("mine") or "").strip()        # 页面上实际选中的「我的答案」
        given = (d.get("given") or "").strip()      # 扩展当时给出的答案
        src = (d.get("source") or "").strip()
        qtype = (d.get("qtype") or "unknown").strip()
        opts = d.get("opts") or {}
        match_id = d.get("match_id") or 0
        # truth/mine 可能是「正确 / 错误」文字（判断题在平台上没有 A./B. 选项），
        # 入题库前统一折算成字母，否则下次从题库取出来是文字，扩展一个选项都点不了
        truth_l = answer_to_letters(truth, opts, qtype) or truth
        mine_l = answer_to_letters(mine, opts, qtype) or mine
        correct = d.get("correct", None)
        if correct is None and mine_l and truth_l:
            correct = (mine_l == truth_l)            # 读不到「我的答案」就只记不判

        action: list[str] = []

        # 1) 答题日志（/api/recent、/api/wrong 都读这个文件）
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "stem": stem,
               "answer": given or truth_l, "given": given, "mine": mine_l, "truth": truth_l,
               "correct": correct, "source": src, "qtype": qtype}
        try:
            p = PROJ / "data" / "answer_log.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            action.append("已记录")
        except Exception as e:
            self.log("日志失败", str(e)[:80])

        # 2) 拿到了平台的正确答案 -> 纠错 / 补库
        #    以前只在「明确答错」时补库；现在「判不出对错但读到了正确答案」也补：
        #    平台的正确答案就是权威数据，补进去下次直接命中，不用再问 AI（省 token）
        if truth_l and stem:
            m = self.bank.get_by_id(match_id) or self.bank.find_exact(stem, opts) or self.bank.best_match(stem, opts)
            if m:
                if correct is not True and m.answer != truth_l:
                    self.bank.update_answer(m, truth_l, source="autocorrect")
                    action.append(f"已纠错题库 {m.answer or '空'}->{truth_l}")
                    self.log("自动纠错", f"{m.answer or '空'} -> {truth_l}  题干 {stem[:24]}")
                elif m.answer == truth_l:
                    action.append("题库本来就对")
            elif correct is not True:
                tag = "autocorrect" if correct is False else "harvest"
                self.bank.add_question(stem, truth_l, source=tag, qtype=qtype, options=opts)
                action.append("已纠错存库" if correct is False else "已按平台答案补库")
                self.log("自动纠错" if correct is False else "补库",
                         f"新增 {truth_l}  题干 {stem[:24]}")

        # 3) 答对且答案来自 AI -> 回存题库（下次直接命中，省一次 AI 调用）
        if correct is True and truth_l and stem:
            if src in ("ai", "deepseek", "ai_search"):
                self.bank.add_question(stem, truth_l, source="ai", qtype=qtype, options=opts)
                action.append("AI答案已回存")
                self.log("AI回存", f"{truth_l}  题干 {stem[:24]}")
            elif match_id:
                try:
                    self.bank.bump_hit(int(match_id))
                except Exception:
                    pass

        return {"ok": True, "action": " / ".join(action) or "未记录", "correct": correct}

    # ---- 统计 ----
    def stats(self) -> dict:
        db = cfg_mod.resolve_path(self.cfg, "bank.db_path", "data/question_bank.db")
        try:
            c = sqlite3.connect(str(db))
            c.row_factory = sqlite3.Row
            src = dict(Counter(r["source"] for r in c.execute("SELECT source FROM questions")))
            typ = dict(Counter(r["qtype"] for r in c.execute("SELECT qtype FROM questions")))
            total = c.execute("SELECT COUNT(*) n FROM questions").fetchone()["n"]
            c.close()
        except Exception as e:
            return {"total": 0, "by_source": {}, "by_type": {}, "error": str(e)}
        return {"total": total, "by_source": src, "by_type": typ}

    def recent(self, n: int = 20) -> list:
        p = PROJ / "data" / "answer_log.jsonl"
        if not p.exists():
            return []
        rows = []
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
        return rows[-n:][::-1]

    def wrong(self, n: int = 50) -> list:
        return [r for r in self.recent(1000) if r.get("correct") is False][:n]


app = App(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
INDEX_HTML = _find("static/index.html").read_text(encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html, code=200):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        qs = urllib.parse.parse_qs(u.query)
        if path == "/" or path == "/index.html":
            return self._html(INDEX_HTML)
        if path == "/api/stats":
            return self._json(app.stats())
        if path == "/api/recent":
            n = int(qs.get("n", ["20"])[0])
            return self._json(app.recent(n))
        if path == "/api/wrong":
            return self._json(app.wrong())
        if path == "/api/log":
            return self._json(app.logs)
        if path == "/api/settings":
            return self._json({"search_enabled": app.search_enabled,
                               "harvest_on_miss": app.harvest_on_miss,
                               "port": app.port})
        if path == "/api/answer":
            stem = qs.get("q", [""])[0]
            qtype = qs.get("type", ["unknown"])[0]
            opts = {}
            try:
                opts = json.loads(qs.get("opts", ["{}"])[0])
            except Exception:
                opts = {}
            return self._json(app.answer(stem, opts, qtype))
        return self._json({"error": "not found"}, 404)

    def do_OPTIONS(self):
        # 跨源预检（插件从 chdex.chdt.cn 调 127.0.0.1 会被浏览器先问一次）
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        if u.path == "/api/feedback":
            try:
                data = json.loads(raw or b"{}")
            except Exception:
                return self._json({"ok": False, "error": "bad json"}, 400)
            try:
                return self._json(app.feedback(data))
            except Exception as e:
                app.log("反馈失败", str(e)[:80])
                return self._json({"ok": False, "error": str(e)[:120]}, 500)
        if u.path == "/api/settings":
            try:
                data = json.loads(raw or b"{}")
            except Exception:
                data = {}
            if "search_enabled" in data:
                app.search_enabled = bool(data["search_enabled"])
                app.log("设置", f"搜题开关 -> {'开' if app.search_enabled else '关'}")
            if "harvest_on_miss" in data:
                app.harvest_on_miss = bool(data["harvest_on_miss"])
                app.log("设置", f"未命中选A看答案 -> {'开' if app.harvest_on_miss else '关'}")
            return self._json({"search_enabled": app.search_enabled,
                               "harvest_on_miss": app.harvest_on_miss})
        return self._json({"error": "not found"}, 404)

    def log_message(self, *a):
        pass  # 静默，避免刷屏


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", app.port), Handler)
    print(f"autoquiz 本地服务已启动： http://127.0.0.1:{app.port}")
    print("浏览器插件将调用 http://127.0.0.1:%d/api/answer" % app.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

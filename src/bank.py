"""题库：SQLite 存储 + 相似度匹配 + 自增长（搜到的新题自动回存）。"""
from __future__ import annotations

import difflib
import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from .config import ensure_dir
from .utils import normalize_text

log = logging.getLogger("autoquiz.bank")


def _fuzzy(a: str, b: str) -> float:
    """返回 0~1 相似度；优先用 rapidfuzz，否则 difflib。"""
    if not a or not b:
        return 0.0
    try:
        from rapidfuzz import fuzz  # type: ignore

        return fuzz.ratio(a, b) / 100.0
    except Exception:
        return difflib.SequenceMatcher(None, a, b).ratio()


def _opt_texts(opts: dict) -> set[str]:
    return {normalize_text(str(v)) for v in (opts or {}).values() if str(v).strip()}


def _opt_sim(qopts: dict, bopts: dict) -> float:
    """选项文字重合度 0~1；任一侧没有选项时返回 -1（表示无法比较）。"""
    a, b = _opt_texts(qopts), _opt_texts(bopts)
    if not a or not b:
        return -1.0
    return len(a & b) / max(len(a), len(b))


@dataclass
class BankMatch:
    id: int
    text: str
    answer: str
    source: str
    qtype: str
    options: dict
    score: float


class QuestionBank:
    def __init__(self, db_path: str | Path, match_threshold: float = 0.80):
        self.db_path = Path(db_path)
        self.match_threshold = float(match_threshold)
        self._lock = threading.RLock()   # 跨线程安全：串行化访问 SQLite
        ensure_dir(self.db_path.parent)
        # check_same_thread=False：允许在 GUI 的后台线程使用该连接
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stem TEXT NOT NULL,
                    stem_norm TEXT NOT NULL,
                    options TEXT,
                    answer TEXT,
                    source TEXT,
                    qtype TEXT,
                    extra TEXT,
                    hit_count INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now','localtime')),
                    updated_at TEXT DEFAULT (datetime('now','localtime'))
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_stem_norm ON questions(stem_norm)"
            )
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) c FROM questions").fetchone()["c"]

    # ---- 写入 ----
    def add_question(self, stem: str, answer: str, source: str = "manual",
                     qtype: str = "single", options: dict | None = None,
                     replace_answer: bool = True) -> int:
        stem = (stem or "").strip()
        if not stem:
            return -1
        stem_norm = normalize_text(stem)
        opts_json = json.dumps(options or {}, ensure_ascii=False)
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM questions WHERE stem_norm=? ORDER BY updated_at DESC LIMIT 1",
                (stem_norm,),
            ).fetchone()
            if row:
                qid = row["id"]
                self._conn.execute(
                    "UPDATE questions SET answer=?, source=?, qtype=?, options=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (answer, source, qtype, opts_json, qid),
                )
                self._conn.commit()
                return qid
            cur = self._conn.execute(
                "INSERT INTO questions(stem, stem_norm, options, answer, source, qtype) VALUES(?,?,?,?,?,?)",
                (stem, stem_norm, opts_json, answer, source, qtype),
            )
            self._conn.commit()
            return cur.lastrowid

    # ---- 查询 ----
    def find_exact(self, stem: str, options: dict | None = None) -> BankMatch | None:
        stem_norm = normalize_text(stem)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM questions WHERE stem_norm=? ORDER BY hit_count DESC, updated_at DESC LIMIT 30",
                (stem_norm,),
            ).fetchall()
        if not rows:
            return None
        if len(rows) == 1 or not options:
            return self._row_to_match(rows[0], 1.0)
        # 同一题干可能有多个版本（选项不同）：挑和页面上选项最接近的那版
        best = self._row_to_match(rows[0], 1.0)
        best_sim = -1.0
        for r in rows:
            q = self._row_to_match(r, 1.0)
            sim = _opt_sim(options, q.options)
            if sim > best_sim:
                best, best_sim = q, sim
        return best

    def get_by_id(self, qid: int) -> BankMatch | None:
        """按 id 取记录（自动纠错要精确定位当时命中的那条）。"""
        try:
            qid = int(qid)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
        return self._row_to_match(row, 1.0) if row else None

    def find_fuzzy(self, stem: str, options: dict | None = None, topk: int = 3) -> list[BankMatch]:
        stem_norm = normalize_text(stem)
        if not stem_norm:
            return []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM questions").fetchall()
        return self._rank(rows, stem_norm, options)[:topk]

    def _rank(self, rows, stem_norm: str, options: dict | None) -> list[BankMatch]:
        scored: list[BankMatch] = []
        hits = None
        try:
            # rapidfuzz 的 C 实现：5 万条也只要几十毫秒；环境里没有才退回 difflib 逐个比
            from rapidfuzz import fuzz, process  # type: ignore

            n = len(stem_norm)
            lo, hi = 0.55 * n, 1.8 * n      # 相似度 0.8 以上，长度不可能差太多，先砍掉一大半
            cand = [r for r in rows if lo <= len(r["stem_norm"]) <= hi]
            choices = [r["stem_norm"] for r in cand]
            hits = [(i, s / 100.0) for _, s, i in process.extract(
                stem_norm, choices, scorer=fuzz.ratio, limit=300,
                score_cutoff=int(self.match_threshold * 100) - 5)]
            rows = cand
        except Exception:
            hits = None
        if hits is None:
            for r in rows:
                s = _fuzzy(stem_norm, r["stem_norm"])
                if s >= self.match_threshold:
                    scored.append(self._row_to_match(r, s))
        else:
            for i, s in hits:
                if s >= self.match_threshold:
                    scored.append(self._row_to_match(rows[i], s))
        if options:
            for m in scored:   # 同题多版本时，按选项文字重合度加权
                sim = _opt_sim(options, m.options)
                if sim >= 0:
                    m.score = round(m.score * 0.85 + sim * 0.15, 4)
        scored.sort(key=lambda m: m.score, reverse=True)
        return scored

    def best_match(self, stem: str, options: dict | None = None) -> BankMatch | None:
        exact = self.find_exact(stem, options)
        if exact:
            return exact
        cands = self.find_fuzzy(stem, options, topk=1)
        # 加权后的分数才是最终可信度；低于阈值宁可交给 AI，也别拿半个相似的旧版本硬答
        if cands and cands[0].score >= self.match_threshold:
            return cands[0]
        return None

    def update_answer(self, match: BankMatch, new_answer: str, source: str = "corrected") -> bool:
        """把某条题库答案改为 new_answer（人工纠错用）。"""
        if not match:
            return False
        with self._lock:
            self._conn.execute(
                "UPDATE questions SET answer=?, source=?, updated_at=datetime('now','localtime') WHERE id=?",
                (new_answer, source, match.id),
            )
            self._conn.commit()
        return True

    def bump_hit(self, match_id: int):
        with self._lock:
            self._conn.execute(
                "UPDATE questions SET hit_count=hit_count+1, updated_at=datetime('now','localtime') WHERE id=?",
                (match_id,),
            )
            self._conn.commit()

    def _row_to_match(self, r: sqlite3.Row, score: float) -> BankMatch:
        return BankMatch(
            id=r["id"],
            text=r["stem"],
            answer=r["answer"],
            source=r["source"],
            qtype=r["qtype"],
            options=json.loads(r["options"]) if r["options"] else {},
            score=score,
        )

    # ---- 初始导入 ----
    def import_seed(self, seed_file: str | Path) -> int:
        p = Path(seed_file)
        if not p.exists():
            log.warning("初始题库文件不存在，跳过: %s", p)
            return 0
        data = json.load(p.open("r", encoding="utf-8"))
        items = data if isinstance(data, list) else data.get("questions", [])
        n = 0
        for it in items:
            stem = it.get("stem") or it.get("text") or it.get("q")
            if not stem:
                continue
            self.add_question(
                stem=stem,
                answer=str(it.get("answer", "")),
                source=it.get("source", "seed"),
                qtype=it.get("type", "single"),
                options=it.get("options"),
            )
            n += 1
        log.info("题库初始导入完成，共 %d 条。", n)
        return n

    def close(self):
        with self._lock:
            self._conn.close()

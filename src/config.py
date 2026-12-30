"""配置加载：读取 config.yaml，提供带默认值的访问。"""
from __future__ import annotations

import copy
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

_DEFAULTS: dict[str, Any] = {
    "capture": {
        "mode": "adb",
        "adb_path": "adb",
        "device": "",
        "screenshot_delay": 0.5,
        "file_path": "",
    },
    "ocr": {
        "backend": "auto",
        "lang": "ch",
        "conf_threshold": 0.45,
        "use_gpu": False,
    },
    "bank": {
        "db_path": "data/question_bank.db",
        "seed_file": "bank/seed.json",
        "match_threshold": 0.80,
        "auto_save_unknown": True,
    },
    "search": {
        "enabled": True,
        "mode": "api",
        "api_url": "",
        "api_key": "",
        "timeout": 10,
        "max_results": 3,
    },
    "output": {
        "verbose": True,
        "show_options": True,
        "save_unknown_raw": True,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _bundle_dir() -> Path:
    """PyInstaller 打包后内置资源的临时目录；未打包时即项目根。"""
    if _is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return resolve_root()


def resolve_root() -> Path:
    """可写项目根：打包后 = exe 所在目录（首次运行会把题库/config 解到这里）；未打包 = src 上一级。"""
    if _is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bootstrap_data() -> Path:
    """打包后首次运行：把内置的 config.yaml / data/question_bank.db / bank/seed.json 复制到 exe 旁。"""
    root = resolve_root()
    if not _is_frozen():
        return root
    bundle = _bundle_dir()
    items = [
        ("config.yaml", root / "config.yaml"),
        ("data/question_bank.db", root / "data" / "question_bank.db"),
        ("bank/seed.json", root / "bank" / "seed.json"),
    ]
    for rel, dest in items:
        src = bundle / rel
        if src.exists() and not dest.exists():
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(str(src), str(dest))
            except Exception:
                pass
    return root


def load_config(path: str | Path | None = None) -> dict:
    """从给定 yaml 加载配置，未提供则寻找 config.yaml。返回带默认值的完整 dict。"""
    root = resolve_root()
    if path is None:
        candidate = root / "config.yaml"
        if not candidate.exists():
            candidate = _bundle_dir() / "config.yaml"   # 打包内置模板
        path = candidate if candidate.exists() else (root / "config.example.yaml")
    path = Path(path)
    user_config: dict = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            user_config = yaml.safe_load(f) or {}
    return _deep_merge(_DEFAULTS, user_config)


def resolve_path(cfg: dict, key: str, default: str) -> Path:
    """将配置中的相对路径基于项目根目录解析为绝对路径。"""
    val = cfg
    for part in key.split("."):
        val = val.get(part, {}) if isinstance(val, dict) else {}
    p = Path(val) if val else Path(default)
    if not p.is_absolute():
        p = resolve_root() / p
    return p


def ensure_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p

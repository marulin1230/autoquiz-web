"""autoquiz 网页版 —— 免安装打包入口（双击 exe 用）。

流程：
  1) 首次运行：把内置的 config.yaml / 题库 释放到 exe 旁边
  2) 启动本地服务 127.0.0.1:8765
  3) 3 秒后自动打开网页控制台

与 webapp/server.py 的分工：server.py 只用管业务逻辑（题库/搜题/API），
本文件负责「打包环境下的路径准备 + 启动 + 出错不闪退」。

也可以直接当脚本跑：python webapp/standalone.py [端口]
"""
from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
DEFAULT_PORT = 8765

_HERE = Path(__file__).resolve().parent
if not FROZEN:
    sys.path.insert(0, str(_HERE.parent))   # 项目根，供 `from src import ...`
    sys.path.insert(0, str(_HERE))          # webapp，供 `import server`


def _setup_console() -> None:
    """让控制台正确显示中文；任何一步失败都退化为「不崩就行」。"""
    try:
        import ctypes
        # 先切 stdout 到 UTF-8，再切控制台代码页，顺序反了会出现乱码
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
        ctypes.windll.kernel32.SetConsoleTitleW("autoquiz 本地服务")
    except Exception:
        for s in (sys.stdout, sys.stderr):
            try:
                s.reconfigure(errors="replace")
            except Exception:
                pass


def _is_our_service(port: int) -> bool:
    """该端口上跑的到底是不是我们自己的服务？（用于「重复双击」的友好处理）"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/settings", timeout=2) as r:
            return b"search_enabled" in r.read()
    except Exception:
        return False


def _open_ui_later(port: int) -> None:
    if os.environ.get("AUTOQUIZ_NO_BROWSER"):
        return                 # 自动化测试用，避免测试时弹浏览器窗口

    def go() -> None:
        time.sleep(3)          # 等 HTTP 真正起来，免得先看到「无法连接」
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


def main() -> int:
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass

    print("=" * 62)
    print("  autoquiz 网页版 · 本地服务")
    print("=" * 62)
    print()

    # 1) 释放数据文件（仅打包版；脚本模式数据本来就在项目里）
    #    必须放在「已在运行」判断之前：否则在新文件夹里双击、而别处已有服务在跑时，
    #    会提前 return，导致这个文件夹永远没有 config.yaml 和题库。
    from src import config as cfg_mod
    if FROZEN:
        cfg_mod.bootstrap_data()
    root = cfg_mod.resolve_root()
    db = cfg_mod.resolve_path(cfg_mod.load_config(), "bank.db_path", "data/question_bank.db")
    print(f"[1/3] 工作目录：{root}")
    print(f"      题库文件：{db}")

    # 2) 已经在跑：不要报错，直接把控制台打开（用户重复双击很常见）
    if _is_our_service(port):
        print()
        print(f"[i] 服务已经在 {port} 端口运行了，无需重复启动。")
        print("    正在为你打开网页控制台 ……")
        _open_ui_later(port)
        time.sleep(4)
        return 0

    # 3) 载入业务模块 —— server.py 在 import 时就会建好 App（读题库、连搜题）
    import server as srv
    print(f"[2/3] 题库已载入：{srv.app.bank.count()} 条")
    if not db.exists():
        print("      ⚠ 题库文件不存在，当前是空库，答题将全部走联网搜题")

    # 4) 起 HTTP 服务
    from http.server import ThreadingHTTPServer
    try:
        srv_http = ThreadingHTTPServer(("127.0.0.1", port), srv.Handler)
    except OSError as e:
        print()
        print("=" * 62)
        print(f"  [错误] 端口 {port} 被占用了：{e}")
        print("=" * 62)
        print()
        print(f"  {port} 端口上跑着别的东西。查一下是谁：")
        print(f"      netstat -ano | findstr :{port}")
        print(f"      taskkill /PID 上面查到的数字 /F")
        print()
        print("  或者换个端口启动 —— 在 cmd 里带参数运行：")
        print(f"      \"{Path(sys.executable).name if FROZEN else 'standalone.py'}\" 8766")
        print("  （也可以右键本程序 → 发送到 → 桌面快捷方式，")
        print("    再右键快捷方式 → 属性 → 在「目标」末尾加上空格和 8766）")
        print()
        print("  注意：换端口后，插件 extension\\content.js 开头两行的端口也要同步改。")
        return 1

    print(f"[3/3] 服务已启动：http://127.0.0.1:{port}")
    print()
    print("  ------------------------------------------------------------")
    print("   *** 答题期间请不要关闭这个窗口 ***")
    print("   关掉它服务就停了，插件会显示「服务未连接」。")
    print()
    print("   网页控制台会自动打开；没弹出就手动访问：")
    print(f"       http://127.0.0.1:{port}")
    print()
    print("   按 Ctrl+C 停止服务。")
    print("  ------------------------------------------------------------")
    print()

    _open_ui_later(port)
    try:
        srv_http.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        try:
            srv_http.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    _setup_console()
    _code = 1
    try:
        _code = main()
    except Exception:
        import traceback
        print()
        print("=" * 62)
        print("  启动失败，错误信息如下（请把这段截图发给我）：")
        print("=" * 62)
        traceback.print_exc()
        _code = 1
    if _code != 0:
        # 双击运行的 exe 出错时窗口会瞬间消失，这里挡住让用户看清报错
        try:
            input("\n按回车键关闭此窗口 ...")
        except Exception:
            time.sleep(20)
    sys.exit(_code)

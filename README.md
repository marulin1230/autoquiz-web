# AutoQuiz Web · 华电网页练习助手

Python 本地服务配合 Chrome 扩展，支持本地 SQLite 搜题、练习反馈和可选的 DeepSeek 查询。请从 [华电 e学网页入口](https://chdex.chdt.cn/app/wechat) 登录并进入练习。扩展沿用 chdex.chdt.cn 全域匹配。

本仓库提供 v1.3.6 网页版源码，不含个人题库、密钥或答题记录。仅在有权限的场景使用。

## 首次安装（Windows）

1. 在 GitHub 点击 **Code → Download ZIP**，完整解压。安装 Python 3.11，在含 requirements.txt 的目录打开 PowerShell。
2. 依次运行以下命令。已有 config.yaml 时跳过复制步骤。

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path config.yaml)) { Copy-Item config.example.yaml config.yaml }
.venv\Scripts\python.exe webapp\standalone.py
```

保留终端窗口，访问 [本地设置页](http://127.0.0.1:8765/) 检查服务。按 Ctrl+C 可停止服务。

3. 在 Chrome 地址栏输入 `chrome://extensions/`，按回车，打开右上角的 **开发者模式**。

![开启开发者模式](docs/developer.png)

4. 点击 **加载已解压的扩展程序**。进入项目中的 webapp 目录，选中 **extension** 文件夹，再点「选择文件夹」。这个文件夹里应有 `manifest.json` 和 `content.js`。

![加载已解压的扩展程序并选择 extension 文件夹](docs/load.png)

5. 确认扩展已启用，打开或刷新 https://chdex.chdt.cn/app/wechat ，登录并进入练习题。看到助手面板后，先检查题干和选项是否识别正确。截图中的路径和旧版本号仅作示例。

## 每次使用

在项目根目录运行 `.venv\Scripts\python.exe webapp\standalone.py`，再打开华电网页进入练习。安装扩展只需一次。面板中的「自动选」「自动提交」「自动下一题」可分别控制。建议初次使用时全部关闭，核对答案后手动操作。请遵守平台使用规则。

- **本地题库**初始为空。练习反馈可补充本地记录。网页本身需要联网。
- **AI 搜题**为可选功能。退出助手后，用记事本打开项目根目录的 `config.yaml`，在 `search → ai → api_key` 填写自己的 DeepSeek 密钥，保持原有缩进，保存后重启并在设置页开启搜题。未命中时题目和选项可能发送给服务商并产生费用。请勿分享填过密钥的目录。
- **未命中选 A 看答案**在本地设置页控制。开启后可能自动提交练习答案并影响练习记录，建议按需开启。

## 常见问题

| 现象 | 处理方法 |
| --- | --- |
| 没有面板 | 确认使用安装了扩展的 Chrome 用户窗口，进入题目页后刷新。 |
| 加载扩展失败 | 选择直接包含 manifest.json 的 webapp/extension 文件夹。移动目录后需要重新加载。 |
| 连接失败 | 检查助手窗口是否仍在运行，访问 http://127.0.0.1:8765/ 。 |
| 更新后想保留记录 | 退出助手，先备份原目录的 data 文件夹和 config.yaml。新版请解压到新目录，避免覆盖个人题库和配置。 |

## 开发与许可

服务入口位于 webapp/standalone.py，接口位于 webapp/server.py，匹配逻辑位于 src/bank.py。修改扩展后，在 chrome://extensions/ 中重新加载并刷新练习页。

源码采用 [MIT 许可证](LICENSE)。许可范围不包括第三方平台内容和题库。

# Star Voice Bot · NapCat 语音机器人管理面板

一个基于 **NapCat** 的 QQ 语音机器人 **Web 管理面板**。

> 说明：我只是借助 AI 在 [NapCat](https://github.com/NapNeko/NapCatQQ) 的基础上做了一个**用户交互界面**（WebUI + 一键启动器），方便不熟悉命令行的朋友配置和使用 QQ 语音机器人。核心的消息收发能力全部来自 NapCat，向 NapCat 项目致敬，希望这个小工具可以帮到大家。

---

## 这是什么

机器人会监听你机器人小号的 QQ 消息（私聊 / 群聊 @），用大模型生成回复并合成语音发送出去。本项目为它提供：

- **图形化管理面板**：浏览器里点几下就能完成全部配置，不用手改 JSON
- **一键启动 / 关闭**：双击启动器即可拉起面板、语音进程与 NapCat；关闭面板窗口，后台进程自动全部停止
- **人格与语气配置**：内置几套人设模板，也可以自由编辑提示词；支持长期记忆
- **首次使用取名字**：第一次打开面板会给机器人取名，名字贯穿整个界面
- **界面小细节**：星夜 / 晴空主题切换（带月亮星星 / 太阳云朵拖尾动画）

## 界面预览

面板包含：概览与控制台、模型与回复、语音与 TTS、人格与语气、在线试聊、记忆管理、运行日志等页面。

## 运行环境

| 项目 | 源码运行 | 免安装版（`StarVoiceBot_share.zip`） |
| --- | --- | --- |
| 操作系统 | Windows 10 / 11（64 位） | Windows 10 / 11（64 位） |
| Python | 3.10+（需加入 PATH） | ❌ 不需要，已内置 |
| 第三方库 | `requests`、`websocket-client`（`setup.bat` 自动装） | ❌ 不需要，已内置 |
| 浏览器 | Chrome 或 Edge（自动弹出面板窗口） | Chrome 或 Edge |
| NapCat | 自行下载解压到 `NapCat.Shell/`（`setup.bat` 会引导） | ✅ 已内置 |

> 懒人推荐：直接下载仓库里的 `StarVoiceBot_share.zip`，解压双击 `StarVoiceBot.exe` 即可，无需安装任何环境（API Key 与音色仍需自行配置，见下方指南）。

## 工作原理

```
┌────────────────┐     ┌──────────────────┐     ┌─────────────┐
│  StarVoiceBot  │────▶│ breeze_daemon.py │────▶│ breeze_tts_ │
│  (启动器 exe)  │     │  (保活守护进程)  │     │ bridge.py   │
└───────┬────────┘     └──────────────────┘     └──────┬──────┘
        │                                              │
        ▼                                              ▼
┌────────────────┐                             ┌───────────────┐
│ webui_server   │◀──── 浏览器面板 ────        │  NapCat (QQ)  │
│ (Web 管理面板) │                             │  消息收发     │
└────────────────┘                             └───────────────┘
```

- **NapCat** 负责和 QQ 通信（本项目不包含、不修改 NapCat 本体）
- **breeze_tts_bridge** 监听 OneBot 消息 → 调用大模型 API 生成回复 → 调用 TTS API 合成语音 → 通过 NapCat 发送
- **breeze_daemon** 负责保活上面的监听器（崩溃自动重启、单实例锁）
- **webui_server + webui_static** 是本项目的核心：本地 Web 管理面板
- **app.py** 是启动器：一键拉起以上所有进程

## 使用方法（源码运行）

> 💡 **不想装环境？** 到 [Releases](../../releases) 页面或本仓库根目录下载 `StarVoiceBot_share.zip`，已内置 Python 环境、全部依赖和 NapCat，解压后双击 `StarVoiceBot.exe` 即可启动；但**首次使用仍需自行配置 API Key 并选取音色**，见下方 [API 配置指南](#api-配置指南)。

1. 双击运行 `setup.bat`（或手动执行下面两步）：
   - 检查 Python 环境（需要 Python 3.10+，[下载地址](https://www.python.org/downloads/)，安装时勾选 "Add Python to PATH"）
   - 自动安装依赖：
     ```bash
     pip install requests websocket-client
     ```
   - 检查 NapCat 是否就位，没有的话提示你下载：
2. 下载并解压 [NapCat](https://github.com/NapNeko/NapCatQQ)（Releases 页面的 `NapCat.Shell.zip`）到项目目录下的 `NapCat.Shell/`
3. 启动：
   ```bash
   python app.py
   ```
4. 浏览器打开 `http://127.0.0.1:8899`（Chrome / Edge 会自动弹出面板）
5. 首次运行会自动生成 `breeze_config.json`，需要填入：
   - **TTS API Key**（语音合成服务）
   - **LLM API Key**（默认对接 DeepSeek，兼容 OpenAI 接口格式）
6. 用你的机器人小号扫码登录 QQ（强烈建议专门注册一个小号，不要用大号）
7. 可选：放一张你喜欢的图片到 `webui_static/avatar.jpg` 作为机器人头像；
   不放的话会使用项目自带的星星图案默认头像

## API 配置指南

机器人回复 = **大模型生成文字** → **语音合成** → **QQ 发送语音**，所以需要两个 API Key + 选一个音色：

### 第 1 步：文字 API（大模型回复）

1. 打开 [DeepSeek 开放平台](https://platform.deepseek.com)，注册并登录
2. 左侧菜单 → **API Keys** → 创建一个 API Key（形如 `sk-xxxx...`）
3. 把 Key 填入面板的 **模型与回复** 页面（默认已对接 DeepSeek，兼容 OpenAI 接口格式）
   > ⚠️ Key 只显示一次，请保存好；账户需要充值少量余额才能调用

### 第 2 步：语音 API（文字转语音）

1. 打开 [Breeze Blue](https://breezeblue.ai/zh/app/home)，注册并登录
2. **注册就送免费积分**，日常陪聊基本够用（用完可再充）
3. 在个人中心 / API 页面创建 API Key（形如 `brz_xxxx...`）
4. 把 Key 填入面板的 **语音与 TTS** 页面

### 第 3 步：选取音色（必做，否则发不了语音）

1. 填好 Breeze Key 后，进入 **语音** 页面
2. 点击 **拉取列表**，面板会从你的 Breeze 账号加载所有可用音色
3. 下拉选择一个你喜欢的音色（也可手动填写 Voice ID，形如 `voc_xxxx`）
4. 保存后在"语音实验室"里输入文字试听，确认效果

### 第 4 步：上线

- 面板内启动 NapCat → 机器人小号扫码登录 QQ
- 用另一个 QQ 私聊它（或群里 @它），就会收到语音回复啦

## 目录结构

```
├── app.py                  # 一键启动器（拉起全部进程、设置窗口图标）
├── webui_server.py         # 本地 Web 服务（配置 / 状态 / 日志 / TTS 试听 API）
├── breeze_tts_bridge.py    # 消息监听 + 大模型回复 + TTS 合成核心
├── breeze_daemon.py        # 监听器保活守护进程
├── webui_static/           # 面板前端（原生 HTML/CSS/JS）
├── napcat-launch-internal.bat  # NapCat 启动脚本
├── make_icon.py            # 图标生成工具（可选）
├── make_shortcut.py        # 桌面快捷方式生成工具（可选）
└── NapCat.Shell/           # NapCat 本体（需自行下载，不入库）
```

## 免责声明

- 本项目**仅供学习和技术交流使用**
- 请遵守 QQ 用户协议及所在地区相关法律法规，**不得用于骚扰、诈骗、垃圾营销等任何违法违规用途**
- 使用机器人小号有被腾讯风控的风险，请自行评估；产生的一切后果由使用者自行承担
- API Key、聊天记录等数据均只保存在本机，请妥善保管，不要把 `breeze_config.json`、`memory.json` 分享给他人

## 致谢

- [NapCatQQ](https://github.com/NapNeko/NapCatQQ) —— 本项目全部 QQ 消息能力的来源，无 NapCat 就没有这个工具
- [DeepSeek](https://www.deepseek.com/) / 各大模型与 TTS 服务商
- 本项目的界面与胶水代码在 AI（Claude / CodeBuddy）协助下完成

## 许可证

本项目代码部分采用 MIT 许可证；NapCat 本体遵循其自身的开源许可证。

# swe-mux

[English](README.md) | [简体中文](README.zh-CN.md)

**面向所有智能体会话的终端复用器，针对手机使用做了大量优化。**

swe-mux 在你自己的计算机上并排运行 Claude Code 和 Codex，旁边还可以开 Antigravity CLI、pi、oh-my-pi、opencode 或任意 Shell；手机通过你自己的 Tailscale 网络打开同样的终端。
我平时会在不同项目里同时开着几个 Claude Code 和 Codex 会话，觉得之前用过的工具（herdr、cmux 和 Orca）在手机端和项目笔记上都不够用，所以做了 swe-mux。
项目采用 Apache-2.0 开源许可证，无需账号，中间没有 swe-mux 服务器，也不收集使用遥测。

[![Claude Code 修复一个错误，请旁边的 Codex 会话检查差异并读取答复；随后在手机上显示同样的两个终端](https://raw.githubusercontent.com/jatoran/swe-mux/master/.github/readme/claude-code-and-codex.webp)](https://swemux.dev/#workbench)

*真实会话，加速部分已标注：Claude Code 修复错误并请 Codex 检查，随后两者都出现在手机上。*

```sh
uv tool install swe-mux   # 或：pipx install swe-mux
swe-mux                   # Windows：打开桌面应用和托盘
swemux start              # Linux 和 macOS：然后打开 http://127.0.0.1:8765
```

使用前需要至少一个你已经在用的智能体 CLI；支持 Windows（桌面应用）、Linux 和 macOS（浏览器）。
[交互式演示](https://swemux.dev/demo/)无需安装任何东西：它是真实界面加上模拟的智能体。
[安装指南（英文）](https://swemux.dev/docs/install/)介绍手机和 Tailscale 的设置。

如果你试用了，非常希望听到你的感受，哪怕只有一句“卡在了哪一步”：问题、想法都可以[提交 issue](https://github.com/jatoran/swe-mux/issues/new)，中文也可以。

## 为什么不直接用 Remote Control？

Claude Code 和 Codex 现在都可以从手机操作。
如果你只用其中一个，先用它自带的方案，因为不需要额外运行任何东西。
swe-mux 适合同时运行多家公司的智能体，把它们的真实终端放在一处的人。

| | Claude Code Remote Control | ChatGPT 应用中的 Codex | swe-mux |
|---|---|---|---|
| 支持的智能体 | Claude Code | Codex | Claude Code、Codex、Antigravity CLI、pi、oh-my-pi 和 opencode 同时运行，以及任意 Shell |
| 手机上看到的 | Claude 应用或浏览器中的对话；`/plugin`、`/resume` 等需要终端的命令只能在本机使用 | ChatGPT 应用中的对话、审批、差异和终端输出 | 与桌面相同的实时终端，旁边还有差异、文件、笔记和开发服务器 |
| 手机如何连接 | 经由 Anthropic API | 经由 OpenAI 的中继 | 经由你自己的 Tailscale 网络 |
| 计算机 | 任何运行 Claude Code 的计算机 | 运行 ChatGPT 桌面应用的 Mac 或 Windows 电脑 | Windows、Linux 或 macOS |
| 账号 | 需要 Claude 订阅，不支持 API 密钥 | 两端登录同一个 ChatGPT 账号 | 各个 CLI 已有的登录方式 |

对方的信息于 2026-12-16 读自其官方文档：[Remote Control](https://code.claude.com/docs/en/remote-control) 和 [remote connections](https://learn.chatgpt.com/docs/remote-connections)。

tmux 加 SSH 应用，走同一个 Tailscale 网络，也完全可行，很多人就是这样用的。
swe-mux 多出来的是：为手机准备的触控布局、每个智能体相同的编辑按键、每个会话的状态，以及终端旁边的笔记、差异和预览。
[对比页面（英文）](https://swemux.dev/compare/)列出了 Orca、herdr 和 tmux，也包括 swe-mux 落后的项目。

## 用途

- **并排运行不同的智能体。**
  把窗口分给 Claude Code、Codex 和任何能在终端里运行的程序。
  侧边栏列出所有项目及其会话，以及哪些在工作、哪些已完成、哪些在等你。
  会话之间可以互发消息，例如让 Claude Code 请 Codex 会话检查它的差异，再收到答复。
  消息会先留在对方会话的队列中等你发送；开启自动投递后会自行送达。
- **在手机上打开同样的终端。**
  手机运行的是和桌面相同的工作区，不是配套应用：实时终端（附带手机键盘上没有的额外按键）、审批、Git 差异审查、文件、项目笔记、提示词队列和推送通知。
  可从浏览器安装为 Web 应用，无需应用商店。
- **每个智能体使用相同的操作方式。**
  在所有已识别的智能体输入框中，Shift+Enter 换行，Ctrl+Backspace 删除一个词，点击即可定位光标，粘贴和文本选择的方式也相同；从 Codex 换到 Claude Code 再换到 pi，操作方式都不会变。
  工作区键位提供 swe-mux、tmux、VS Code、Vim 和 Emacs 预设。

手机端：答复等待中的智能体，然后打开它正在构建的应用。视频长 50 秒，录制自演示。

https://github.com/user-attachments/assets/87d1c12c-8cfc-4632-a3bf-8d8c11f364a5

## 其他功能

以下功能都是可选的，不需要的可以不用。

- **启动、恢复和分叉会话。**
  在任意窗格输入 `claude` 或 `codex`，即可原地转为受跟踪的会话。
  可以恢复任何已识别智能体的对话，从任意消息处分叉 Claude 对话，以及重启智能体并继续同一对话。
- **用语音管理项目。**
  唤醒词加命令短语可以发送听写内容、中断智能体、朗读最后一条回复，或在某个项目中启动新的智能体，这些命令不需要等待模型调用。
  其余内容交给助手，它可以告诉你哪些会话需要处理，执行重要操作前会先确认。
  语音识别在你自己的计算机上运行；助手使用你配置的模型端点。语音识别和语音命令目前仍为英语。
- **每个项目都有自己的笔记。**
  每个项目的笔记使用边输入边渲染的 Markdown 编辑器，桌面和手机都能使用，选中的内容可以直接作为提示词发给智能体。
- **了解配额用在了哪里，并切换账号。**
  每个已保存的 Claude 和 Codex 账号都显示 5 小时及每周配额窗口，用量区分为 swe-mux 会话使用和其他地方使用。
  登录 `agy` 后，Antigravity 的配额也会显示在旁边。
  在你自己拥有的账号之间切换系统登录只需一次点击。
- **在手机上打开开发服务器。**
  主机 `127.0.0.1` 上的服务器可作为桌面或手机的预览窗格打开，支持热重载，无需暴露额外端口。
- **查看智能体加载和执行了什么。**
  智能体标签页列出 Claude Code 或 Codex 会话可见的工具、技能、MCP 服务器、插件和钩子。
  可集中阅读 CLAUDE.md、AGENTS.md 和 Claude 记忆，并同时搜索所有智能体的历史对话。
- **找出智能体遗留的进程。**
  每个进程和监听端口都关联到启动它的会话，会话结束后仍在运行的会被标记。
  不会自动终止任何进程。
- **排队、定时和合入。**
  在运行中的轮次后排入提示词，让智能体安排自己的后续运行，并在你批准的检查通过后合入已完成的分支。
- **重启和更新时继续工作。**
  独立监督进程持有每个终端，swe-mux 重启期间仍可输入。

## 界面语言

同一个应用和安装程序同时包含英文与简体中文。
首次设置时，或在 **设置 → 常规 → 语言** 中，选择 **English** 或 **简体中文**。
尚未保存选择时，界面跟随受支持的浏览器语言；无法匹配时使用英文。
保存的选择同时适用于桌面和手机，不会重启会话或丢失草稿。

语言切换涵盖 swe-mux 控件、帮助、状态标签和应用消息。
终端输出、智能体回复、你自己的内容、命令语法和语音命令短语保持原来的语言。

## 运行位置与数据

智能体 CLI 在你计算机上的真实终端中运行，使用你已有的登录和订阅。
项目、历史和设置都保存在本机，没有 swe-mux 账号、服务器或使用遥测。
智能体仍会访问各自的提供商，可选集成和每日更新检查也会使用网络。

独立监督进程持有终端，因此会话可以在 swe-mux 重启或更新后继续。
重启计算机或断电会结束活动进程；之后可以看到可阅读的记录，并从中继续。

## 安装

swe-mux 已发布到 PyPI。
wheel 包是纯 Python 包，包含构建好的前端，因此安装无需 Node，也无需检出源码。

```sh
# 推荐：隔离环境，并将所有命令加入全局 PATH。
uv tool install swe-mux
swe-mux  # Windows：打开桌面应用和托盘

# 不使用 uv 时，可用同样隔离且加入 PATH 的安装方式。
pipx install swe-mux
swe-mux  # Windows：打开桌面应用和托盘
```

Windows 上完成以上步骤即可：运行 `swe-mux`，会打开原生窗口并显示托盘图标，无需控制台或额外安装。
引导设置提供开始菜单、桌面及登录时启动快捷方式，并检测已配置的项目。
设置、界面导览和可选入门步骤始终可从侧边栏「用量」上方的「入门指南」访问。

其他平台，或希望只使用浏览器时，运行 `swemux start`。
它会将守护进程放入后台，并在 <http://127.0.0.1:8765> 开始提供服务后返回。
关闭终端不会停止它；`swemuxd --shutdown` 会停止守护进程及其会话。
如果希望在前台查看日志，可直接运行 `swemuxd`。
`swemux doctor` 提供只读健康报告，涵盖守护进程、监督进程、前端构建、检测到的智能体 CLI、tailnet 监听和后台循环。

从 v0.1.2 起，[发布页面](https://github.com/jatoran/swe-mux/releases)提供 **Windows 安装程序**和便携压缩包。
安装程序**没有代码签名**，首次运行时 SmartScreen 会警告；通过 PyPI 安装则不会出现该提示。
`winget install swe-mux.swe-mux` 运行的是同一个安装程序。

Python 安装本身无法创建快捷方式；设置过程会提供开始菜单、桌面和登录时启动快捷方式，`swemux install-shortcut --startup` 也可直接创建。

从源码运行、升级、PATH 故障排查及卸载：参见[运行与维护指南（英文）](.docs/development/OPERATOR_LIFECYCLE.md)。

### 要求

- Python 3.12+，以及用于安装的 uv 或 pipx。
- 至少一个已安装并登录的智能体 CLI。swe-mux 不负责安装、管理或代理它们。
- 可选 Tailscale，用于从手机访问守护进程。
- **只有从源码构建前端时**才需要 Node 22.6+；发布的 wheel 已包含前端。

设备端语音是可选功能，只有你明确点击后才会获取。
相关库和模型下载一次，并根据固定哈希校验；你提出请求前不会下载。
**两种支持的语音转文本配置都在你自己的计算机上解码**：faster-whisper 或 Windows 语音识别。
没有云端语音路径，也不会回退到浏览器；缺少引擎时，转录会返回带类型的错误，不会将音频发送到其他位置。
文本转语音同样如此，唯一例外是明确标为实验性的 Edge TTS 提供商，它会访问外部服务，并要求先确认披露说明。

## 首次使用

引导设置依次为 **使用模式 → 智能体 → 项目 → 键位**。
选择智能体后，近期项目文件夹会在后台出现。
可以筛选并选择这些文件夹，也可以手动添加。
点击「开始工作」会启动选定的 Shell 或智能体；权限、模型、语音、桌面、手机和界面导览等可选步骤仍可在「入门指南」中访问。

创建项目并指向现有文件夹。
`Ctrl+Shift+Enter` 在项目根目录打开终端，`Ctrl+Shift+P` 或 `F1` 打开命令面板。
只有你提出请求后才会启动进程。

然后照常输入 `claude`、`codex` 或其他 CLI 命令。
swe-mux 将自己的启动器放在该终端 PATH 的最前面，因此普通命令会将当前终端原地提升为智能体会话。
窗格和回滚缓冲保持不变，同时增加对话记录、状态、队列和上下文用量。

「运行」菜单可启动智能体、Shell、工作树会话或导入的任务。
导入任务包括 VS Code 任务、`package.json` 脚本和 `.swe-mux/actions.toml`。
只有其确切的当前内容受信任后才可运行。
参见[项目操作（英文）](.docs/design/features/project-actions.md)。

## 平台支持

每次推送时，CI 都会在 Windows、Linux 和 macOS 上构建、验证 wheel 并进行安装冒烟检查，还会从源码检出启动真实守护进程，验证 Shell 服务和正常退出。
目前没有 CI 作业从**已发布的产物**启动守护进程，验证范围到此为止。

- **Windows 10/11 是主要验证平台。**
  完整检查在此运行，包括真实 ConPTY 集成和 Playwright 渲染器测试；原生桌面应用目前也仅在此平台发布。
- **Linux 使用无界面守护进程和浏览器**，有必需的 CI 检查。
  原生 Linux 桌面应用和安装程序仍在规划中，当前界面通过浏览器使用。
- **macOS 使用守护进程和浏览器客户端**，有必需的 CI 检查，包括源码守护进程测试。

各项支持声明的依据见[跨平台验证记录（英文）](.docs/development/CROSS_PLATFORM_FINDINGS.md)。

## 远程访问

守护进程监听 localhost 和此计算机检测到的 Tailscale IPv4 地址；`swemuxd --local-only` 可限制为本地访问。
**Tailscale 策略就是访问边界。**
swe-mux 没有自己的登录，因此任何能访问这台计算机的 tailnet 设备都能使用它的终端；请像对待 SSH 一样对待它。
如果有其他人共用你的 tailnet，请先用 `swemuxd --local-only` 启动，或在 Tailscale 策略中限制可以访问这台计算机的设备。

浏览器会限制纯 HTTP 下的剪贴板和麦克风。
如需这些功能，可在前面配置 Tailscale Serve：`tailscale serve --bg http://127.0.0.1:8765`。
不支持 `0.0.0.0`、直接绑定局域网、Funnel、端口转发或公网入口。
参见[远程访问说明（英文）](.docs/design/features/remote-access.md)。

## 配置与数据

配置文件是数据目录中的 `config.toml`。
Windows 默认目录为 `~/.mux`；Linux 为 `$XDG_DATA_HOME/swe-mux`，未设置时使用 `~/.local/share/swe-mux`；macOS 为 `~/Library/Application Support/swe-mux`。
已有的 `~/.mux` 始终优先，`MUX_DATA_DIR` 可覆盖所有默认选择。

## 提供商账号

「设置 → 账号」可保存 Claude 和 Codex 登录，跟踪各账号的订阅窗口，并一键切换系统级登录。
只复制身份验证信息。

此功能用于**一个人在自己拥有并付费的账号之间切换**，代替提供商 CLI 原本要求的退出和登录流程。
它不是账号池，也不是绕过用量限制的方法。
账号不会在人与人之间共享，凭据保存在本地，仅发送到提供商自身的端点；会话不会进行负载均衡，切换始终由用户明确发起。
参见[范围与条款（英文）](.docs/design/features/provider-accounts.md)。

## 文档

已发布的英文文档：<https://swemux.dev/docs/>。
维护中的设计约定从[系统概览](.docs/design/00_OVERVIEW.md)开始，[文档路由](.docs/CLAUDE.md)将各子系统指向负责说明它的文档。

## 问题、想法和错误

三者都可以提交到 [Issues](https://github.com/jatoran/swe-mux/issues)，再小也没关系：让你困惑的步骤和崩溃一样有用，中文也可以。
`swemux doctor` 会输出只读健康报告，有助于排查安装问题。

## 参与贡献

欢迎贡献。
请描述问题，而非只提出修复方案。

[`CONTRIBUTING.md`](CONTRIBUTING.md) 说明变更需要满足的要求；[`CLAUDE.md`](CLAUDE.md) 说明开发规则；安全漏洞请按 [`SECURITY.md`](SECURITY.md) 报告。

## 许可证

swe-mux 使用 [Apache License 2.0](LICENSE)。
署名信息见 [`NOTICE`](NOTICE)，许可证中商标保留条款允许和不允许的行为见 [`TRADEMARK.md`](TRADEMARK.md)。

贡献通过 [DCO 签署](CONTRIBUTING.md) 提交，即 `git commit -s`，不要求 CLA。
CLA 会允许项目日后将你的贡献改用其他许可证；DCO 不会，这是有意作出的选择。

随 swe-mux 再分发的第三方软件列在 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。
该文件由 `packaging/license_audit.py` 根据锁文件生成，以避免偏差。
swe-mux 不分发 GPL 或 AGPL 代码；`pystray` 以 LGPL 许可、可替换源码的形式包含在程序包中。

### 与智能体供应商无隶属关系

swe-mux 启动和观察其他供应商发布的编程智能体 CLI，包括 Anthropic 的 Claude Code 和 OpenAI 的 Codex CLI。
它**不隶属于 Anthropic、OpenAI 或其他相关供应商，也未获得其认可、赞助或认证**。
使用这些名称仅为说明某项功能适用于哪个工具。
你使用自己的账号，并遵守与各供应商的协议运行这些 CLI；可选的 OpenRouter 和 Hugging Face 集成也一样。

可选的 Edge TTS 集成有所不同：上游客户端使用 Microsoft Edge 面向消费者的朗读端点，无需 API 密钥，也没有公开的第三方服务合同，因此选择它前必须明确确认披露说明。
该客户端使用 LGPL，仅在独立的受管理 Python 或操作者提供的 Python 中运行，不包含在冻结应用包中。
这一软件边界本身并不能解决 Microsoft 服务条款方面的问题。


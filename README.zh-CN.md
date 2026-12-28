<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="apps/web/src/assets/opendirector-header-dark.png" />
    <source media="(prefers-reduced-motion: reduce)" srcset="apps/web/src/assets/opendirector-header-light.png" />
    <source media="(prefers-color-scheme: dark)" srcset="apps/web/src/assets/opendirector-header-dark.gif" />
    <img src="apps/web/src/assets/opendirector-header-light.gif" alt="OpenDirector 动画 Logo" width="330" />
  </picture>
</p>

<p align="center">
  <strong>和 Agent 一起做视频。</strong>
</p>

<p align="center">
  <img src="docs/guides/assets/opendirector-creative-harness.jpg" alt="OpenDirector 开源创作平台，展示七种智能体集成以及本地和在线模型" width="900" />
</p>

<p align="center">
  <a href="https://github.com/ThinkFlowLab/OpenDirector/releases/latest">
    <img src="https://img.shields.io/github/v/release/ThinkFlowLab/OpenDirector?style=flat-square&amp;color=111111&amp;label=%E7%89%88%E6%9C%AC" alt="最新版本" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-Apache%202.0-4B5563?style=flat-square" alt="Apache 2.0 许可" />
  </a>
  <a href="https://github.com/vllm-project/vllm-omni">
    <img src="https://img.shields.io/badge/Powered%20by-vLLM--Omni-4169E1?style=flat-square" alt="由 vLLM-Omni 提供推理支持" />
  </a>
</p>

<p align="center">
  <a href="https://thinkflowlab.github.io/OpenDirector/zh-cn/#download">
    <img src="https://img.shields.io/badge/下载桌面版-macOS%20%7C%20Windows-2563EB?style=flat-square" alt="下载 macOS 或 Windows 版" />
  </a>
  <a href="https://pypi.org/project/opendirector/">
    <img src="https://img.shields.io/badge/PyPI-opendirector-3775A9?style=flat-square&amp;logo=pypi&amp;logoColor=white" alt="PyPI 上的 opendirector" />
  </a>
  <a href="https://www.npmjs.com/package/dsh-opendirector">
    <img src="https://img.shields.io/badge/npm-dsh--opendirector-CB3837?style=flat-square&amp;logo=npm&amp;logoColor=white" alt="npm 上的 dsh-opendirector" />
  </a>
</p>

<p align="center">
  <a href="https://space.bilibili.com/3747582748658251">
    <img src="https://img.shields.io/badge/Bilibili-OpenDirector-00A1D6?style=flat-square&amp;logo=bilibili&amp;logoColor=white" alt="OpenDirector 官方 B 站账号" />
  </a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#产品宣传片">产品宣传片</a> ·
  <a href="#架构">架构</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#短片示例我们还能赢">短片示例</a> ·
  <a href="#文档">文档</a> ·
  <a href="#社区交流">社区交流</a> ·
  <a href="https://thinkflowlab.github.io/OpenDirector/zh-cn/">官方网站</a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

---

**OpenDirector 是一款开源 AI 视频创作与剪辑工具。** 从一份剧本或一段视频开始，让 AI 助手设计分镜、生成画面、替换角色。你随时可以接手改台词、挑镜头，在时间线上剪出成片，导出 MP4。

- **生成视频** · 在同一个工程里使用 HappyWan、Kling 4.5 Preview、Muse Video 2、Seedance 2.6、MAGI-2 和 MiniMax-H3 等商业模型。
- **修改已有视频** · 在[角色替换工坊](docs/guides/character-workshop.zh-CN.md)里按镜头换人，也可以用 vLLM-Omni 部署的 FastH3 局部重拍、擦除字幕或续写视频。
- **在自己的设备上创作** · 通过 ComfyUI 或 vLLM-Omni 运行[本地模型](docs/guides/local-models.zh-CN.md)，生成视频、图片、音乐和配音。
- **桌面与浏览器** · 在电脑上打开桌面版，或用 [Docker](docs/guides/docker.zh-CN.md) 把 OpenDirector 装到 NAS 或 Linux 服务器上，打开浏览器就能剪片。

你和 Agent 共用一个可编辑的工程。你可以随时切换**对话**和**画布**。任何能运行本机命令的 Agent 都可以调用 [`opendirector cli`](docs/guides/cli.md)，继续操作这个工程。

## 架构

[![OpenDirector 架构：使用入口、本地 Project Host、模型服务与数据边界](docs/guides/assets/architecture.zh-CN.svg)](docs/guides/assets/architecture.zh-CN.svg)

OpenDirector 的创作框架（Creative Harness）通过本地 Project Host 连接应用和 CLI。Host 管理工程状态，也负责运行任务。

- **使用入口。** 桌面应用、浏览器和 CLI 都连接同一个本地 Host。外部 Agent 使用各自的凭证。OpenDirector 的模型凭证单独保存。
- **本地 Host。** 用户和 Agent 共用命令和工程状态。Host 对两者使用同一套校验，并返回操作回执。关闭桌面窗口后，Host 仍会继续处理已提交的任务。
- **模型服务。** 你可以在「模型接入」中配置托管 API，或接入 vLLM-Omni 等自部署服务。Host 按同一套模型能力规则校验这些服务。vLLM-Omni 是可选接入。
- **数据边界。** 工程、素材、编辑历史与凭证留在本机。每次生成只会把提示词和参考素材发送到你配置的模型服务。退出应用后，已提交的任务可能继续执行和计费。

<a name="最新动态"></a>

## 最新动态 🔥

- [2026/12/27] 我们发布了 [v0.1.11](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.11)，可以先确认计划再执行，在画布上直接做动效，并原生支持 Windows ARM64。
  - 💬 **先定计划，再动手**：在「询问」模式下回答 Agent 的问题，改好计划，确认后再开始执行。
  - ✨ **画布动效**：直接在画布上制作、预览和调整动效，再到改版后的动效编辑器里精修。
  - 🗣️ **角色音色**：为每个角色保存默认音色，在新对白中复用。
  - 🎬 **Kling 4.5 Preview 多图参考**：通过可灵官方 API 生成视频时，最多可使用 9 张参考图。
  - 🖼️ **本地图片模型**：在配备 NVIDIA 显卡的 Windows 电脑上运行 Qwen-Image-2.1-Turbo（仅限非商用），或试用实验性的 MiniMax-H3-Image。
  - 📦 **原生支持 ARM64**：可在 NVIDIA RTX Spark 上安装 Windows ARM64 桌面版，或在 NVIDIA DGX Spark 上运行 Linux ARM64 Docker 镜像。
  - 🔌 **接入 MCP 客户端**：在兼容的本地 Agent 中添加 `opendirector mcp`，让它直接操作你的工程。
- [2026/12/21] 我们发布了 [v0.1.9](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.9)，带来更强的视频生成、编辑和本地创作能力。
  - 🎬 **前沿视频模型**：用 HappyWan、Kling 4.5 Preview、Muse Video 2、Seedance 2.6 生成镜头，用 HappyWan 优速版生成 4K HDR 视频。
  - 🎭 **角色替换工坊**：自动拆分镜头，选中要替换的人物，其他镜头保留原片。
  - ✂️ **AI 视频编辑**：用 HappyWan Edit 一次修改多个镜头，还能局部重拍、擦除字幕、续写视频。
  - 📝 **剧本转分镜**：导入 Word 剧本，AI 自动拆成可编辑的分镜，改好台词就能逐镜生成视频。
  - 💻 **本地 AI 创作**：用 MiniMax H3 Lite 生成视频，通过 ComfyUI 或 vLLM-Omni 在本地画分镜、作曲、配音。
  - 📦 **NAS 部署**：用 Docker 把 OpenDirector 装到 NAS 或个人服务器上，打开浏览器就能剪片。
- [2026/12/11] 我们发布了 [v0.1.8](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.8)，让新镜头沿用原片的动作和机位。
  - 🎥 **结构参考与视频脱模**：从原片提取动作和机位，用它们指导新镜头的生成。
  - 💻 **本地视频生成**：在 Windows 电脑上运行 MiniMax H3 Lite，直接在本机生成视频。
  - ✨ **局部修改动效**：在 Motion Studio 里选中要改的部分，其他动效保持原样。
  - 🎧 **文字生成音频**：写下想听到的声音，让 Seed Audio 1.5 生成音频。
- [2026/12/04] 我们发布了 [v0.1.7](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.7)，推出动效工作台 Motion Studio。
  - ✨ **动效制作**：在浏览器里编辑动效，也能用命令行直接渲染 MP4。
  - 💬 **对话与画布**：在对话里告诉 AI 你想做什么，再切到画布上亲手调整。
  - 🔗 **视频导入**：粘贴网页链接，把视频导入工程。
  - 🎞️ **版本对比与导出**：对比同一镜头的不同版本，挑出喜欢的一版导出，还能在本地压缩视频。
- [2026/11/21] 我们发布了 [v0.1.5](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.5)，把 OpenDirector 带到 Mac 和 Windows 桌面。
  - 🖥️ **桌面安装包**：下载 macOS（Apple 芯片）或 Windows（x64）安装包，直接在电脑上开始创作。
  - 🎬 **示例画布**：一键导入官方示例，看看镜头怎么编排，再动手改出自己的版本。
- [2026/11/06] 我们发布了 [v0.1.0](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.0)，从生成素材到导出成片，一个工程就能完成。
  - 🎨 **AI 生成**：用 AI 为视频创作素材。
  - ✂️ **画布编辑**：把素材放到画布上，边整理边剪辑。
  - 🎬 **时间线导出**：把镜头按顺序排到时间线上，导出成片。

## 产品宣传片

https://github.com/user-attachments/assets/2a22030b-fb9b-4043-95cc-1ba88c377fb0

*OpenDirector 产品宣传片 · 58 秒 · 1920 × 1080 · 30 fps · [在官网观看](https://thinkflowlab.github.io/OpenDirector/zh-cn/#promo)*

这段视频演示对话和画布的切换、模型接入，以及本地导出 MP4。

## 核心能力

- 在对话或画布中使用内置助手或外部 Agent。
- 在对话中上传 DOCX、XLSX 或 CSV 后，点击 **将原文放入画布**，即可把可读正文和表格复制到可编辑文本节点。Excel 只读取可见工作表和公式已有的计算结果。单张表格超过 12,000 个单元格（含补齐的空格和表头）时，请先拆分。此操作不会发送消息或调用模型。为支持重试，当前标签页会在会话存储中暂存提取的原文和放置参数，放置成功或服务端明确拒绝后清除。
- 用已接入的模型生成文字、图片、音频和视频。可以把已有素材用作参考，复用图片预设，或从生成历史里对比版本。
- 编辑图片、视频和音频，或在 Motion Studio 里制作声明式动效。
- 在时间线上编排片段和字幕，在本地导出 MP4。

## 短片示例：《我们还能赢》

[查看短片制作过程，试用 Creative Harness 工作流。](https://thinkflowlab.github.io/OpenDirector/zh-cn/guides/creative-harness/)

《我们还能赢》是一支关于 Dota 2 中年云玩家的 60 秒短片。OpenDirector 工程里有剧本、六个生成镜头，以及导出成片用的时间线。镜头由部署在 [vLLM-Omni](https://github.com/vllm-project/vllm-omni) 上的 FastH3 生成。

[![《我们还能赢》的 OpenDirector 真实制作画布，展示剧本、六个镜头、时间线与合成成片](docs/guides/assets/dota2-short-film-canvas.jpg)](docs/guides/assets/dota2-short-film-canvas.jpg)

*点击画布图片查看原图。*

**成片示例**

https://github.com/user-attachments/assets/11babc03-e35c-40e7-b5f6-7d476b6bf11a

[下载原始成片（MP4，15.7 MiB）](docs/guides/assets/dota2-short-film.mp4?raw=true) · 60 秒 · 1280 × 720 · 24 fps · 配乐：《岁月神偷》。

## 快速开始

### 安装桌面版

[下载 macOS（Apple 芯片）或 Windows（x64 或 ARM64）安装包](https://thinkflowlab.github.io/OpenDirector/zh-cn/#download)，安装后打开 OpenDirector。

首次打开时提示“无法验证”或“已损坏”？请按 [macOS 首次打开指南](docs/guides/installation.zh-CN.md#macos-first-launch)核对安装包并处理对应提示。

### 一句话安装

把下面这句话发给能使用终端的 AI 助手。

```text
请按这个技能安装并启动 OpenDirector。https://github.com/ThinkFlowLab/OpenDirector/blob/main/skills/opendirector/SKILL.md
```

### 手动安装

#### 用 pip 安装

需要 Python **3.11+**，支持 macOS 15+（Apple 芯片）、Windows（x64 或 ARM64）和 Linux x64（glibc 2.35+）。

```sh
python -m pip install opendirector
opendirector serve
```

打开 `opendirector serve` 打印的地址。处理视频需要安装支持 `libx264` 的 FFmpeg 和 ffprobe。

#### 安装 DeepSeek Harness 插件

在 DeepSeek Harness 桌面版中打开**插件**，点击**添加插件**。输入 `dsh-opendirector`，点击**安装**。

<img src="docs/guides/assets/dsh-plugin-install.jpg" alt="DeepSeek Harness 桌面版的添加插件对话框，已输入 dsh-opendirector" width="900" />

#### 从源码安装

从源码安装需要 Python **3.11+**、Node.js **24.22.1+**（含 npm）、Git、支持 `libx264` 的 FFmpeg 以及 ffprobe。建议用虚拟环境安装 Python 依赖，避免和其他项目冲突。

在 macOS 或 Linux 上运行以下命令。

```sh
git clone https://github.com/ThinkFlowLab/OpenDirector.git
cd OpenDirector
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
opendirector serve
```

打开 <http://127.0.0.1:8000>。安装过程自动构建前端，无需另行运行 npm 命令。Windows、macOS 环境准备及更新步骤见[安装指南](docs/guides/installation.zh-CN.md)。

要使用 AI 对话和生成，先在「设置 → 模型接入」中配置模型服务。要剪辑已有素材，直接从本机上传。参阅[制作第一支短片](docs/guides/user-guide.zh-CN.md#制作第一支短片)。

> 建议用 Chrome 或 Edge 从时间线导出 MP4。导出结束前，保持编辑器打开。

## 文档

- [安装与更新](docs/guides/installation.zh-CN.md) — 环境准备、各平台安装、启动与更新。
- [在 Windows 上运行 MiniMax H3 Lite](https://thinkflowlab.github.io/OpenDirector/zh-cn/guides/local-minimax-h3/) — 在本机生成视频。
- [使用指南](docs/guides/user-guide.zh-CN.md) — 创作模式、模型接入、AI 协作、画布、媒体编辑与导出。
- [故障排查](docs/guides/user-guide.zh-CN.md#故障排查) — 安装、网络与代理直连、生成、保存与导出问题。
- [业务 CLI](docs/guides/cli.md) — 通过终端或 Agent Shell 操作工程与 Motion Studio。
- [DeepSeek Harness 插件](plugins/deepseek-harness/README.md) — 连接 OpenDirector，在 DSH 中查找工程并打开画布。
- [文档索引](docs/README.md) — 架构、开发与验证文档。

## 社区交流

加入 **OpenDirector with vLLM-Omni (3)** 微信群，交流使用经验和分享作品。教学视频和精选作品见 [B 站官方账号](https://space.bilibili.com/3747582748658251)。

<p align="center">
  <a href="docs/guides/assets/opendirector-wechat-group-3.png">
    <img src="docs/guides/assets/opendirector-wechat-group-3.png" alt="OpenDirector with vLLM-Omni (3) 微信群二维码" width="320" />
  </a>
</p>

可以[在 GitHub 给仓库加 Star](https://github.com/ThinkFlowLab/OpenDirector)，支持项目。

<p align="center">
  <a href="https://www.star-history.com/#ThinkFlowLab/OpenDirector&amp;Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=ThinkFlowLab/OpenDirector&amp;type=Date&amp;theme=dark" />
      <img src="https://api.star-history.com/svg?repos=ThinkFlowLab/OpenDirector&amp;type=Date" alt="ThinkFlowLab/OpenDirector 的 GitHub Star 数量变化趋势" width="800" />
    </picture>
  </a>
</p>

## 参与贡献

在 [Issues](https://github.com/ThinkFlowLab/OpenDirector/issues) 反馈问题或提出建议。代码和文档改动通过 Pull Request 提交。开发检查见[验证指南](docs/development/validation.md)。

## 许可

OpenDirector 以 [Apache License 2.0](LICENSE) 发布。随本应用分发的第三方组件，以及 `src/assets` 下的美术资源，见 [NOTICE](NOTICE)。

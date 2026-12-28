<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="apps/web/src/assets/opendirector-header-dark.png" />
    <source media="(prefers-reduced-motion: reduce)" srcset="apps/web/src/assets/opendirector-header-light.png" />
    <source media="(prefers-color-scheme: dark)" srcset="apps/web/src/assets/opendirector-header-dark.gif" />
    <img src="apps/web/src/assets/opendirector-header-light.gif" alt="OpenDirector — animated logo" width="330" />
  </picture>
</p>

<p align="center">
  <strong>Make videos with your AI agent.</strong>
</p>

<p align="center">
  <img src="docs/guides/assets/opendirector-creative-harness.jpg" alt="OpenDirector — The Open-Source Creative Harness, showing seven agent integrations and local and online models" width="900" />
</p>

<p align="center">
  <a href="https://github.com/ThinkFlowLab/OpenDirector/releases/latest">
    <img src="https://img.shields.io/github/v/release/ThinkFlowLab/OpenDirector?style=flat-square&amp;color=111111&amp;label=Release" alt="Latest release" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-Apache%202.0-4B5563?style=flat-square" alt="Apache 2.0 License" />
  </a>
  <a href="https://github.com/vllm-project/vllm-omni">
    <img src="https://img.shields.io/badge/Powered%20by-vLLM--Omni-4169E1?style=flat-square" alt="Powered by vLLM-Omni" />
  </a>
</p>

<p align="center">
  <a href="https://thinkflowlab.github.io/OpenDirector/en/#download">
    <img src="https://img.shields.io/badge/Download-macOS%20%7C%20Windows-2563EB?style=flat-square" alt="Download for macOS and Windows" />
  </a>
  <a href="https://pypi.org/project/opendirector/">
    <img src="https://img.shields.io/badge/PyPI-opendirector-3775A9?style=flat-square&amp;logo=pypi&amp;logoColor=white" alt="opendirector on PyPI" />
  </a>
  <a href="https://www.npmjs.com/package/dsh-opendirector">
    <img src="https://img.shields.io/badge/npm-dsh--opendirector-CB3837?style=flat-square&amp;logo=npm&amp;logoColor=white" alt="dsh-opendirector on npm" />
  </a>
</p>

<p align="center">
  <a href="https://space.bilibili.com/3747582748658251">
    <img src="https://img.shields.io/badge/Bilibili-OpenDirector-00A1D6?style=flat-square&amp;logo=bilibili&amp;logoColor=white" alt="OpenDirector official Bilibili account" />
  </a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#overview">Overview</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#what-you-can-do">Features</a> ·
  <a href="#example-film-we-can-still-win">Example film</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="#community">Community</a> ·
  <a href="https://thinkflowlab.github.io/OpenDirector/en/">Website</a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

---

**OpenDirector is an open-source AI video editor.** Start with a script or a clip. Ask your AI agent to storyboard a scene, generate shots, or replace a character. Take over at any point to rewrite dialogue, choose takes, and cut them together on the timeline before exporting an MP4.

- **Generate video** with HappyWan, Kling 4.5 Preview, Muse Video 2, Seedance 2.6, MAGI-2, and MiniMax-H3 in the same project.
- **Edit existing footage** in the [Character Replacement Workshop](docs/guides/character-workshop.md), or use FastH3 on vLLM-Omni to reshoot part of a clip, remove subtitles, or extend a shot.
- **Create locally** with [local models](docs/guides/local-models.md) running on ComfyUI or vLLM-Omni. Generate video, images, music, and speech.
- **Choose where to work.** Use the desktop app or deploy OpenDirector on your NAS or Linux server with [Docker](docs/guides/docker.md) and edit in your browser.

You and your agent work on the same editable project. Switch between **Chat** and **Canvas**, or let any local agent that can run shell commands use the [`opendirector` CLI](docs/guides/cli.md) to work on that project.

## Architecture

[![OpenDirector architecture: endpoints, the local Project Host, model services, and the data boundary](docs/guides/assets/architecture.en.svg)](docs/guides/assets/architecture.en.svg)

OpenDirector’s creative harness connects the app and CLI to a local Project Host. The Host manages project state and runs jobs.

- **Endpoints.** The desktop app, browser, and CLI connect to the same local Host. External agents use their own credentials. OpenDirector keeps its model credentials separate.
- **Local Host.** Users and agents share project state and call the same commands. The Host validates those commands and returns operation receipts. Closing the desktop window leaves the Host and its running jobs active.
- **Model services.** Configure hosted APIs and self-hosted services such as vLLM-Omni in Model connections. The Host checks both against the same model capability rules. vLLM-Omni is an optional integration.
- **Data boundary.** Projects, assets, edit history, and credentials stay on your machine. For each generation, OpenDirector sends only the prompt and reference media to your configured model service. A submitted job can keep running and incur charges after you quit the app.

<a name="news"></a>

## News 🔥

- [2026/12/27] We released [v0.1.11](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.11) with plans you can confirm first, motion on the canvas, and native Windows ARM64 support.
  - 💬 **Plan first, then run**. In Ask mode, answer the Agent's questions, revise its plan, and confirm it before work starts.
  - ✨ **Motion on the canvas**. Create, preview, and adjust motion graphics in place, then fine-tune them in the redesigned studio.
  - 🗣️ **Character voices**. Save a default voice for each character and reuse it in new dialogue.
  - 🎬 **Kling 4.5 Preview multi-image support**. Use up to 9 reference images to generate a video through the official Kling API.
  - 🖼️ **Local image models**. Run Qwen-Image-2.1-Turbo (non-commercial license) or the experimental MiniMax-H3-Image on Windows with an NVIDIA GPU.
  - 📦 **Native on ARM64**. Install the Windows ARM64 desktop app on NVIDIA RTX Spark or run the Linux ARM64 Docker image on NVIDIA DGX Spark.
  - 🔌 **MCP clients**. Add `opendirector mcp` to a compatible local agent so it can work on your projects.
- [2026/12/21] We released [v0.1.9](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.9) with new ways to generate, edit, and create videos locally.
  - 🎬 **Video models**. Generate shots with HappyWan, Kling 4.5 Preview, Muse Video 2, or Seedance 2.6. Use HappyWan Prime for 4K HDR.
  - 🎭 **Character Replacement Workshop**. Detect cuts automatically, replace a character in selected shots, and keep the rest of the footage.
  - ✂️ **AI video editing**. Edit multiple shots with HappyWan Edit, reshoot a region, remove subtitles, or extend a clip.
  - 📝 **Script to storyboard**. Import a Word script and turn it into an editable storyboard, ready to generate shot by shot.
  - 💻 **Local AI creation**. Run MiniMax H3 Lite for video and other models for images, music, and speech with ComfyUI or vLLM-Omni.
  - 📦 **NAS deployment**. Run OpenDirector on your NAS or home server with Docker and edit in your browser.
- [2026/12/11] We released [v0.1.8](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.8) with new ways to carry movement and camera angles into a new shot.
  - 🎥 **Structure references and blockouts**. Use the movement and camera angles from a reference clip to guide a new shot.
  - 💻 **Local video generation**. Run MiniMax H3 Lite on your Windows PC to generate video locally.
  - ✨ **Motion Studio**. Select the part of a motion graphic you want to change and keep the rest intact.
  - 🎧 **Text to audio**. Describe the sound you want and generate it with Seed Audio 1.5.
- [2026/12/04] We released [v0.1.7](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.7) with Motion Studio for creating motion graphics.
  - ✨ **Motion graphics**. Edit motion graphics in your browser or render an MP4 from the command line.
  - 💬 **Chat and Canvas**. Describe your idea in Chat, then switch to Canvas to refine it by hand.
  - 🔗 **Video import**. Paste a web link to bring a video into your project.
  - 🎞️ **Compare and export**. Compare takes, export your favorite, and compress the video locally.
- [2026/11/21] We released [v0.1.5](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.5) for Mac and Windows.
  - 🖥️ **Desktop installers**. Install the app on a Mac with Apple silicon or a Windows x64 PC.
  - 🎬 **Example canvas**. Import the sample canvas in one click, explore the shots, and make your own version.
- [2026/11/06] We released [v0.1.0](https://github.com/ThinkFlowLab/OpenDirector/releases/tag/v0.1.0) with the tools to take a video from the first asset to the final cut.
  - 🎨 **AI generation**. Generate assets for your video with AI.
  - ✂️ **Canvas editing**. Organize and edit your media on the canvas.
  - 🎬 **Timeline export**. Arrange your shots on the timeline and export the finished video.

## Overview

https://github.com/user-attachments/assets/2a22030b-fb9b-4043-95cc-1ba88c377fb0

*OpenDirector overview · 58 seconds · 1920 × 1080 · 30 fps · [Watch on the website](https://thinkflowlab.github.io/OpenDirector/en/#promo)*

The demo shows Chat and Canvas, model connections, and local MP4 export.

## What you can do

- Use the built-in assistant or an external agent to create in Chat or Canvas.
- Attach a DOCX, XLSX or CSV in Chat and choose **Place original on canvas** to copy readable text and tables into an editable node. Only visible worksheets and saved formula values are included. Split tables over 12,000 cells (including padding and headers) before placing them. This action never sends a message or runs a model. Until placement succeeds or the server rejects it, the current tab keeps the extracted text and placement details in session storage for retries.
- Generate text, images, audio, and video with the models you connect. Reuse assets as references and compare versions in the generation history. Image presets store settings you want to use again.
- Edit images, video, and audio. Create declarative motion graphics in Motion Studio.
- Arrange clips and captions on the timeline and export an MP4 locally.

## Example film: We Can Still Win

[See how we made the film and try the creative harness workflow.](https://thinkflowlab.github.io/OpenDirector/en/guides/creative-harness/)

*We Can Still Win* (《我们还能赢》) is a 60-second short about a middle-aged Dota 2 player. The OpenDirector project contains the script, six generated shots, and the timeline used to export the film. The shots came from FastH3 running on [vLLM-Omni](https://github.com/vllm-project/vllm-omni).

[![The We Can Still Win project in OpenDirector, showing its script, six shots, timeline, and rendered film](docs/guides/assets/dota2-short-film-canvas.jpg)](docs/guides/assets/dota2-short-film-canvas.jpg)

*Select the canvas image to view it at full resolution.*

**Finished film**

https://github.com/user-attachments/assets/11babc03-e35c-40e7-b5f6-7d476b6bf11a

[Download the original film (MP4, 15.7 MiB)](docs/guides/assets/dota2-short-film.mp4?raw=true) · 60 seconds · 1280 × 720 · 24 fps · Music: 《岁月神偷》.

## Quick start

### Install the desktop app

[Download the installer](https://thinkflowlab.github.io/OpenDirector/en/#download) for macOS (Apple Silicon) or Windows (x64 or ARM64). Install the app, then open OpenDirector.

If macOS can’t verify OpenDirector or says it’s damaged, follow the [macOS first-launch guide](docs/guides/installation.md#macos-first-launch) to check the installer and identify the alert.

### Install with AI

Send this prompt to an assistant with terminal access.

```text
Install and start OpenDirector using https://github.com/ThinkFlowLab/OpenDirector/blob/main/skills/opendirector/SKILL.md
```

### Manual installation

#### Install with pip

Use Python **3.11+** on macOS 15+ (Apple Silicon), Windows (x64 or ARM64), or Linux x64 (glibc 2.35+).

```sh
python -m pip install opendirector
opendirector serve
```

Open the address printed by `opendirector serve`. For video processing, install FFmpeg with `libx264` and ffprobe.

#### Install the DeepSeek Harness plugin

In DeepSeek Harness Desktop, open **Plugins** and select **Add plugin**. Enter `dsh-opendirector` and select **Install**.

<img src="docs/guides/assets/dsh-plugin-install.jpg" alt="The Add plugin dialog in DeepSeek Harness Desktop with dsh-opendirector entered" width="900" />

#### Install from source

Source installation requires Python **3.11+**, Node.js **24.22.1+** with npm, Git, and FFmpeg/ffprobe with `libx264`. We recommend a virtual environment for the Python dependencies.

Run these commands on macOS or Linux.

```sh
git clone https://github.com/ThinkFlowLab/OpenDirector.git
cd OpenDirector
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
opendirector serve
```

Open <http://127.0.0.1:8000>. Installation builds the frontend automatically; no separate npm commands are needed. See the [installation guide](docs/guides/installation.md) for Windows, macOS prerequisites, and updates.

To use AI chat and generation, configure a service in **Settings → Model connections**. To edit existing media, upload it from your machine. See [Make your first short film](docs/guides/user-guide.md#make-your-first-short-film).

> Use Chrome or Edge for browser-side timeline MP4 export, and keep the editor open while rendering.

## Documentation

- [Installation and updates](docs/guides/installation.md) — Prerequisites, platform instructions, startup, and updates.
- [Run MiniMax H3 Lite on Windows](https://thinkflowlab.github.io/OpenDirector/en/guides/local-minimax-h3/) — Generate video on your own hardware.
- [User guide](docs/guides/user-guide.md) — Creation modes, model connections, AI collaboration, canvas, media editing, and export.
- [Troubleshooting](docs/guides/user-guide.md#troubleshooting) — Installation, proxy/network settings, generation, saving, and export issues.
- [Business CLI (Chinese)](docs/guides/cli.md) — Drive projects and Motion Studio from a terminal or Agent Shell.
- [DeepSeek Harness plugin](plugins/deepseek-harness/README.en.md) — Connect to OpenDirector, find a project in DSH, and open its canvas.
- [Documentation index (Chinese)](docs/README.md) — Architecture, development, and validation documents.

## Community

Join **OpenDirector with vLLM-Omni (3)** on WeChat to discuss the app and share your videos. For tutorials and videos made with OpenDirector, follow the [official Bilibili account](https://space.bilibili.com/3747582748658251).

<p align="center">
  <a href="docs/guides/assets/opendirector-wechat-group-3.png">
    <img src="docs/guides/assets/opendirector-wechat-group-3.png" alt="QR code for the OpenDirector with vLLM-Omni (3) WeChat group" width="320" />
  </a>
</p>

You can support the project by [starring it on GitHub](https://github.com/ThinkFlowLab/OpenDirector).

<p align="center">
  <a href="https://www.star-history.com/#ThinkFlowLab/OpenDirector&amp;Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=ThinkFlowLab/OpenDirector&amp;type=Date&amp;theme=dark" />
      <img src="https://api.star-history.com/svg?repos=ThinkFlowLab/OpenDirector&amp;type=Date" alt="GitHub stars over time for ThinkFlowLab/OpenDirector" width="800" />
    </picture>
  </a>
</p>

## Contributing

Report bugs or suggest changes in [Issues](https://github.com/ThinkFlowLab/OpenDirector/issues). Submit code or documentation changes through a pull request. See the [validation guide (Chinese)](docs/development/validation.md) for development checks.

## License

OpenDirector is released under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for the third-party components distributed with this application and for the artwork under `src/assets`.

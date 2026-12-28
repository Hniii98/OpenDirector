# <img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/d5e67bb68f953861d591d3206344b046f3936b79/plugins/deepseek-harness/icon-64.png" width="32" height="32" alt="" /> OpenDirector

## 让 DeepSeek 帮你剪视频

**「我换了第三个镜头。保留这一版，把开场剪到两秒。」**

OpenDirector 是一款开源视频编辑器。在 DeepSeek Harness（DSH）里说出想法，让它用已有素材剪出第一版。在 OpenDirector 画布上挑镜头、在时间线上调节奏，保存后回到会话，让 DSH 读取你的改动继续剪。你们编辑的是同一个工程。

在 DSH 桌面版打开 **插件 → 添加插件**，输入 `dsh-opendirector`，点击 **安装**。

[看 6 个镜头剪成的短片](https://thinkflowlab.github.io/OpenDirector/zh-cn/#film) · [看产品演示](https://thinkflowlab.github.io/OpenDirector/zh-cn/#promo) · [English](https://github.com/ThinkFlowLab/OpenDirector/blob/main/plugins/deepseek-harness/README.en.md)

[![《我们还能赢》的 OpenDirector 工程画布，左侧是剧本，右侧是六个镜头、剪辑时间线和成片预览](https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/d5e67bb68f953861d591d3206344b046f3936b79/docs/guides/assets/dota2-short-film-canvas.jpg)](https://thinkflowlab.github.io/OpenDirector/zh-cn/#film)

《我们还能赢》的六个镜头由 FastH3 生成，在 OpenDirector 中剪辑。[看剧本和制作过程](https://thinkflowlab.github.io/OpenDirector/zh-cn/guides/creative-harness/)

## 第一次打开，选哪个服务？

从 DSH 侧栏打开 **OpenDirector**。已经看到工程列表或「当前工作区暂无工程」？连接已就绪，点 **返回会话**。否则打开服务菜单，按你的情况选一项。

| 你的情况 | 操作 |
| --- | --- |
| 已经在用 OpenDirector 桌面应用 | 选 **桌面应用**。已运行就点 **连接**，未运行就打开开关。 |
| 新电脑，想直接在 DSH 里开始 | 选 **后台服务 → 安装并启动**。已有后台服务时，直接连接或打开开关。 |
| 工程在 NAS 或服务器上 | 选 **远程服务**，输入已授权的 HTTPS 地址或本机隧道地址，点 **连接**。会话调用还需要在 DSH 所在设备安装 OpenDirector CLI。 |

Windows x64 和 Apple 芯片 Mac 支持自动准备后台服务依赖，也可选择 **桌面应用 → 下载安装**。已有服务占用工作区时，直接连接它即可。

<details>
<summary>查看 DSH 插件安装截图</summary>

![在 DeepSeek Harness 的添加插件窗口输入 dsh-opendirector](https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/3a198ba61cbc3754e6afb5e4da87ca9735269760/docs/guides/assets/dsh-plugin-install.jpg)

</details>

## 选一条指令，开始第一次创作

下面两条路径都可以先试，不用配置视频生成模型。DSH 需要可用的对话模型和执行工具的权限。首次打开 OpenDirector 若出现欢迎页，按提示连接助手。示例中的工程名可以替换成你自己的。

### 我有素材，想剪个 15 秒预告

还没有工程？先在 DSH 里说「新建一个叫『旅行』的 OpenDirector 工程」。在侧栏点工程名打开画布，把视频拖进工程。等保存完成，再回到 DSH 发送下面这句话。

> 找到「旅行」工程，列出视频素材的名称和时长。按“出发、途中、到达”给我一份 15 秒剪辑方案，标明每段素材的入点和出点。看不出内容的片段先问我，暂时不要改工程。

确认方案后再发下一条。

> 按刚才的方案新建一条名为「旅行预告」的时间线，把片段排好，保留原时间线和源素材。完成后告诉我实际总时长和各段顺序。

想看成片？在时间线上检查剪辑点和声音，确认后导出 MP4。

### 我只有一个想法，想拍一支咖啡广告

> 设计一支 15 秒的咖啡馆广告。从清晨开门到客人喝下第一口，拆成 5 个镜头，每镜 3 秒。先在会话里列出镜号、画面和声音，等我确认。不要生成图片或视频。

喜欢这版？再发一条，把它变成可以亲手修改的文字卡。

> 确认这版。新建「咖啡馆」工程，把每个镜头分别写成一张可编辑的画布文本卡，标题带镜号和时长，按顺序横排。只写文字，完成后告诉我工程 ID。

在侧栏 **搜索工程** 中输入「咖啡馆」或工程 ID，打开工程。你应该能看到 5 张文字卡。试着把第 3 张改成「咖啡倒进透明冰杯，冰块轻响」，等到显示已保存。

### 让 DSH 接着你的修改做

> 重新读取「咖啡馆」画布，先复述第 3 张卡现在的内容。保留我的改动，给出两个能接上这个镜头的结尾，先别写回工程。

选择结尾后，可以继续让 DSH 修改文字卡。准备好生成镜头时，在 OpenDirector 的 **设置 → 模型接入** 配置视频模型，先试一镜，满意后再生成其余镜头。云端调用可能收费，本地模型受平台和硬件限制。

## 还能用它做什么？

《玉子市场》角色替换实测 · 用 HappyWan Edit 替换 45 秒片段中的三位角色。点击图片放大对比原片和替换后的画面。

<a href="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-02.png"><img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-02.png" width="48%" alt="《玉子市场》单人和双人镜头替换前后对比" /></a>
<a href="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-03.png"><img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-03.png" width="48%" alt="角色替换工坊中的三组角色参考图" /></a>

<details>
<summary>让 DSH 帮你定位要替换的镜头</summary>

> 查看我已有的咖啡广告时间线，列出店主出镜的镜头和时间码。我想把开门镜头里的店主换成参考图里的人，其他镜头保持原样。先帮我找出对应的素材。

打开[角色替换工坊](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/character-workshop.zh-CN.md)，选择镜头和要替换的人物，添加参考图，预览结果后再决定用哪一版。

</details>

- **视频模型** · HappyWan、Kling 4.5 Preview、Seedance 2.6、MAGI-2、Meta Muse Video 2
- **修改已有视频**。用 vLLM-Omni 部署的 FastH3 局部重拍、擦除字幕或续写视频。
- **在本机生成素材**。接入 [ComfyUI 或 vLLM-Omni](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/local-models.zh-CN.md)，生成画面、音乐和配音。
- **在多台设备上继续剪辑**。用 [Docker](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/docker.zh-CN.md) 把 OpenDirector 部署到 NAS 或 Linux 服务器，再从 DSH 连接远程服务。

## 安装与连接常见问题

<details>
<summary>后台服务需要哪些依赖？安装卡住了怎么办？</summary>

后台服务从 PyPI 安装。Windows x64 和 Apple 芯片 Mac 会自动下载缺少的 uv、Python 3.12、FFmpeg 和 ffprobe，不修改系统 PATH。其他平台需预装 uv、FFmpeg 和 ffprobe。

安装前，面板会显示后台服务的最新兼容版本。安装过程中，进度旁会显示版本号。如果没查到版本，点击 **重新检测**，或直接安装，DSH 会再查一次。

安装后台服务时，面板显示当前阶段和上次进展时间。两分钟没有切换阶段时，先检查网络和磁盘，等任务结束再重试。重新打开面板可查看同一安装任务。安装失败后，选择 **查看桌面应用** 可以先查看状态，确认后再安装或连接。切换不会搬移工程。

</details>

<details>
<summary>下载源与安装校验</summary>

后台服务和桌面应用沿用 `~/.opendirector/.opendirector/local-inference/download-sources.toml` 的下载策略。自定义工作区时使用对应的本地推理目录。每次任务按类别在首次下载前选一次源。默认模式和 `prefer-mirrors` 选择响应最快的可用镜像，仅在没有可用镜像时选择官方源。`custom` 仅使用自定义镜像和官方源，`official-only` 禁用镜像。配置无效时仅使用官方源。

插件使用 `pypi` 下载 uv 和已锁定的官方包文件，使用 `pip` 查询版本和解析依赖，使用 `python` 下载解释器，使用 `github` 下载媒体工具。插件默认补充清华和阿里云索引、npmmirror 的 Python 发行文件和 gh-proxy.com 的媒体工具代理。自定义列表按类别替换默认值。镜像可以看到下载请求。索引决定依赖版本和哈希，请仅使用可信索引。uv 和媒体工具使用插件内置的 SHA-256 校验。

桌面应用按同一策略查询版本、下载安装包。默认可用 AtomGit 和 GitHub，切换界面语言不改变下载源。自定义 GitHub 代理可传输安装包，校验值必须来自发布方。仅使用官方源或自定义代理时，需能访问 GitHub 获取校验值。

</details>

<details>
<summary>找不到以前的工程？</summary>

DSH 会优先连接当前工作区里已启动的服务。桌面应用和后台服务默认共享 `~/.opendirector` 里的工程，Python 运行环境各自独立。两种版本可以同时安装。指定启动时，如果另一种服务已占用工作区，请连接已有服务，或先关闭它再启动所选版本。

在 **搜索工程** 中输入部分名称或工程 ID，点击结果打开画布。切换工作区后，新建 DSH 会话继续创作。原服务上的任务会继续运行。

> 找出名称里带「咖啡馆」的工程，按最近修改时间排序。列出工程名和 ID，先别打开工程。

启动 DSH 前，将 `OPENDIRECTOR_ROOT` 设为工程所在的工作区。旧版 DSH 工作区位于 `$DSH_HOME/opendirector-connector/workspace`，默认路径为 `~/.dsh/opendirector-connector/workspace`。切换目录会保留原位置的工程。

</details>

<details>
<summary>断开、关闭、卸载或升级后台服务和桌面应用</summary>

**断开 DSH 连接** 或退出 DSH 后，服务会继续运行。要停止 DSH 启动的服务，等任务完成后关闭后台服务开关并确认。如果是你自己启动的服务，请在启动它的应用或终端里关闭。

选择 **重启** 会先关闭原进程。连接外部服务不会自动获得控制权。外部桌面应用仅连接时，面板会说明当前只有连接权限，并提供 **重启桌面应用** 入口；确认后会先接管再重启，取消不会发送请求或自动接管。要单独管理从其他地方启动的桌面应用，可先选择 **接管桌面应用**。操作中断后，请检查当前状态再重试。

要卸载 DSH 安装的后台服务，先关闭服务，再点击 **卸载后台服务**。核对版本号后，点击 **确认卸载**。DSH 只移除这个版本的运行环境，保留工程、素材和设置。

服务菜单会提示可用更新。等任务完成后，点击 **立即升级**。安装和升级时，DSH 从配置的索引确定版本，按工作区 `download-sources.toml` 中的镜像策略下载，失败时停止，重新发起任务时再选源。

DSH 验证桌面应用安装后，选择 **桌面应用**，打开开关即可启动并连接。关闭窗口只会隐藏桌面应用，断开连接也不会停止服务。退出会停止桌面应用及其服务。重启会先退出原进程，启动新实例，并尝试恢复原有桌面连接。要退出或重启，先保存工作并等待任务完成，再点击开关，选择 **确认退出** 或 **重启**；接管后也可在服务条直接选择 **重启桌面应用** 并确认，取消不会停止服务。退出后，点击 **卸载桌面应用** 并确认即可移除应用。上述操作也适用于你手动安装或启动的桌面应用。工程、素材和设置会保留。

旧版 Windows 桌面应用可能需要按 **Ctrl+Q** 才能退出。退出后在 DSH 中重新检测。

两个版本都可在停止时升级，升级后保持停止。运行中升级桌面应用时，请按提示退出，Windows 可用 **Ctrl+Q**。卸载前请接入存放自定义工程目录的磁盘，以便 DSH 检查工程位置。

</details>

[制作第一支短片](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/user-guide.zh-CN.md) · [OpenDirector 官网](https://thinkflowlab.github.io/OpenDirector/zh-cn/) · [GitHub](https://github.com/ThinkFlowLab/OpenDirector)

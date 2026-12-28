# 本地 H3 运行时

Windows 上的 MiniMax H3 Lite 与三个图片模型按宿主机架构共享官方 ComfyUI 0.49.0 NVIDIA 便携包：
x64 使用 `ComfyUI_windows_portable_nvidia.7z`（内含 Python 3.13 和 PyTorch 2.14.1+cu130），
ARM64 使用 `ComfyUI_windows_portable_nvidia_arm64.7z`（内含 Python 3.14 和 PyTorch 2.16.0.dev20261026+cu134），
桌面应用均无需系统 Git、Python 或 pip。

共享引擎位于本地推理根目录下的 `engines/comfyui-nvidia-{version}-{sha}`，
其中 `sha` 为便携包 SHA-256 摘要的前 12 位。跨进程文件锁
`engines/.comfyui-portable-{version}.lock` 保护安装和校验，下载权重前释放。
x64 既有独立运行时继续使用原目录；Windows ARM64 保留既有独立 x64 目录文件不动，
统一选用架构对应的共享引擎并复用可用权重。

每个配方都有独立的进程、端口、`state.json`、`runtime.json`、输入输出、用户配置和日志。

| 模型 | 配方 ID | 默认端口 | 默认目录 |
| --- | --- | ---: | --- |
| MiniMax H3 Lite | `comfyui-h3-lite` | 18188 | `local-h3` |
| MOSS-Image-SFT | `moss-image-sft-comfyui` | 18288 | `local-moss-sft` |
| MiniMax-H3-Image | `comfyui-h3-image` | 18388 | `local-minimax-image` |
| Qwen-Image-2.1-Turbo | `comfyui-qwen-image-21-turbo` | 18488 | `local-qwen-image-21-turbo` |

[#856](https://github.com/ThinkFlowLab/OpenDirector/issues/856) · [#933](https://github.com/ThinkFlowLab/OpenDirector/issues/933) · [#714](https://github.com/ThinkFlowLab/OpenDirector/issues/714)

## 接入 ComfyUI 模型

在 `packages/core/src/opendirector/local_comfyui/models/` 中定义配方 ID、模型 ID、
权重版本、工作流和采样参数。H3 Lite 的视频工作流单独放在 `h3_workflow.py`。
图片模型在 `image_runtime.py` 中组装配方、安装器与管理器。
`image_base.py` 里的图片公共类只依赖共享服务。

在 `application/providers/local_engines.py` 中接入部署管理，在
`integrations/comfyui.py` 中处理生成请求和结果转换。为新模型分配独立的状态目录
和端口。运行 `lint-imports` 检查共享服务是否引入了对模型实现的依赖。

## 安装内容

| 组件 | 来源 | 大小 |
| --- | --- | --- |
| ComfyUI NVIDIA 便携包 | GitHub Releases 或 gh-proxy.com | 下载约 2.06 GB、解压约 4.6 GB（x64），或下载约 1.90 GB、解压约 4.1 GB（ARM64） |
| 本地 C++ 运行库 | PyPI 上固定的 `msvc-runtime 14.51.36231`（x64 用 `cp313-win_amd64`，ARM64 用 `cp314-win_arm64`），校验大小和 SHA-256，x64 提取三个 DLL 到内嵌 Python 目录，ARM64 额外提取 PyTorch 所需的 OpenMP 运行库 `vcomp140.dll` | 下载约 2 MB（x64）或约 3.6 MB（ARM64） |
| 扩散模型 `minimax_h3_fl2va_pruned_w6a8` | ModelScope `Comfy-Org/minimax-H3` | 15.98 GB |
| 文本编码器 `qwen3vl_32b_minimax_h3_nvfp4_awq` | ModelScope | 15.69 GB |
| 视频 VAE `minimax_h3_video_vae_int8_convrot` | ModelScope | 2.81 GB |
| 音频 VAE `minimax_h3_audio_vae_fp32` | ModelScope | 0.61 GB |
| Turbo LoRA `minimax_h3_fl2v_turbo_8step_v1.0` | ModelScope | 1.96 GB |

新安装的 H3 权重默认保存在推理账户的 `~/.cache/huggingface/hub`。设置里手动选择的目录下的 `hub` 优先。未手动选择时，缓存根目录依次采用 `HF_HUB_CACHE`、`$HF_HOME/hub`、`$XDG_CACHE_HOME/huggingface/hub` 或上述默认值。权重仍从 ModelScope 下载，直接使用缓存根目录下的 `diffusion_models/`、`text_encoders/`、`vae/` 和 `loras/`。安装目录下的 `models/` 只用于读取缓存中缺少的既有权重。新下载统一写到当前缓存。

H3 依次使用 `OPENDIRECTOR_LOCAL_H3_ROOT`、安装弹窗保存的路径、
`OPENDIRECTOR_LOCAL_MODELS_ROOT` 下的 `local-h3`，最后回退到
工程数据目录下的 `.opendirector/local-inference/local-h3`。下载支持断点续传，完成后按固定
SHA-256 校验，再去除 `.part` 后缀。

MOSS-Image 的每个权重文件在下载前会比较 Hugging Face（及其已配置镜像）和
ModelScope 的真实 Range 下载速度，选择更快的可用来源。传输失败会写入来源健康缓存，
下一个来源继续使用同一个 `.part` 文件。ModelScope 提供校验值相同的
`Comfy-Org/MOSS-Image` 权重和归档的 lvladikov LoRA 文件。

## 推理引擎

**本地模型 → 推理引擎** 页可以单独管理运行环境。部署时会复用已就绪的引擎，
缺少时自动下载。删除引擎会保留模型记录、权重和私有数据。删除前需先停止使用该引擎的
所有模型，等待部署、生成任务和下载结束。

通过 `GET /api/local-models/frameworks` 查询引擎，或使用
`GET /api/local-models?library=true` 同时获取模型库、部署和引擎列表。
下载与删除分别调用 `POST /api/local-models/frameworks/{id}/install` 和
`POST /api/local-models/frameworks/{id}/remove`。Windows ComfyUI 的引擎 ID 为
`comfyui-cuda`。

## H3 Lite 环境要求

- Windows x64 或 Windows ARM64 和 NVIDIA 显卡。硬件检查要求至少 8 GiB 显存、30 GiB 内存和
  580 或更高版本的 NVIDIA 驱动，推荐 16 GiB 显存与 64 GiB 内存。
  CUDA 运行库随 PyTorch 提供。
- 全新安装 `t2v`、`i2v` 和 `flf2v` 需约 46.5 GiB 可用空间（权重 34.5 GiB，
  环境预留 12 GiB）。四项能力全选约需 63.2 GiB，其中权重占 51.2 GiB。
- 首次下载需要访问 ModelScope、PyPI 以及 GitHub Releases 或已配置的代理。
  之后生成完全在本地进行。

## 安装与运行

1. 进入**设置 → 模型接入 → 本地模型 → 模型库**，找到 **MiniMax H3 Lite**，
   点击**部署模型**。
2. 选择所需能力，检查磁盘空间并阅读许可。同意后勾选许可框，点击**下载所选能力**。
3. 安装完成后，在模型卡片点击**启动模型**。在视频节点选择 MiniMax H3 Lite
   即可生成视频。用完后点击**停止模型**。API 关闭时也会停止托管服务。

部署完成后自动注册本地视频连接，其中 `protocol` 为 `comfyui`，
`modelId` 为 `minimax-h3-lite`，`connectionType` 为 `self_hosted`，
`authMode` 为 `none`。服务停止时，模型选择器会禁用该连接。

### 配方接口

H3 专属命令行和 HTTP 路由已移除。请使用 OpenDirector API，以下路径均以
`/api/local-models/recipes/comfyui-h3-lite` 为前缀。请求需携带
`X-OpenDirector-Request: 1` 请求头，请求体使用 JSON。

| 方法与前缀后的路径 | 用途 |
| --- | --- |
| `GET /setup` | 查询 `catalog` 和 `status`，其中 `status.install` 提供安装进度。 |
| `GET /hardware?capabilities=t2v,r2v` | 检查硬件并返回按字节计的分盘 `space` 计划。省略参数时按 `t2v`、`i2v` 和 `flf2v` 计算。显式传入 `capabilities=` 时新增下载为零，仍显示已装能力占用。 |
| `POST /pick-folder` | 在 API 所在机器打开 Windows 原生文件夹选择窗口。 |
| `PUT /root` | 传入绝对路径 `path` 和布尔值 `move`，更改 H3 目录。 |
| `POST /actions` | 部署、启动、重启、停止或移除该模型。 |
| 直接向前缀发送 `GET` | 读取当前 `deployment`，包括部署 ID 和状态。 |

接受许可后，向 `POST /actions` 发送以下请求体可安装文生视频和全能参考能力。

```json
{"action":"deploy","acceptLicense":true,"capabilities":["t2v","r2v"]}
```

部署在后台进行。等到 `deployment.installed` 为 `true` 并确认没有错误后再启动。
后续操作使用返回的部署 ID。H3 Lite 的启动请求体如下。

```json
{"action":"start","deploymentId":"comfyui-h3-lite"}
```

停止与重启分别使用 `stop`、`restart` 和同一个部署 ID。如需单独卸载全能参考，
发送 `{"action":"remove","deploymentId":"comfyui-h3-lite","capabilities":["r2v"]}`。
图片模型通过 `GET /api/local-models/recipes/{recipe_id}/space` 查询空间计划。
MOSS 支持用 `?accelerated=true` 将加速适配器计入计划。

托管的 ComfyUI 服务只监听回环地址。客户端调用受保护的接口时会自动携带每次启动时
写入 `runtime.json` 的 `X-OpenDirector-Token`。当 `runtime.json` 由共享该目录的
另一部署持有时，启动认证令牌写入当前引擎目录下的 `.runtime-<hash>.json` 记录文件。
健康检查无需该令牌。

## 设置界面与能力

在模型卡片点击**查看详情**即可调整已安装的能力。

- **文生视频**、**图生视频**、**首尾帧** 共用 `fl2va` 扩散模型与 8 步 Turbo LoRA。
- **全能参考**（`r2v`）额外下载 `ref2va` 扩散模型与 4 步 LoRA，解锁视频节点的参考模式。

弹窗显示硬件检查结果和各项能力的安装进度，共享权重只计一次。空间计划按磁盘列出
新增下载量、长期占用、安装峰值还需的空间、已缓存大小和缺口。Windows 图片模型使用相同口径。

- 通过校验的文件和 `.part` 已完成分块可抵扣下载量。只有当前版本通过校验的归档文件和
  可续传的分块能抵扣运行包预留。解压不完整时，仍需为重新解压预留空间。
- 已就绪的运行时按实际占用计入长期用量，无需额外安装空间。
  引擎与权重缓存位于不同磁盘时，安装器会分别检查可用空间。
- H3 硬件检查可复用 `%LOCALAPPDATA%/OpenDirector/verified-weights.json`
  或 `~/.local/share/OpenDirector/verified-weights.json` 中的权重校验记录。
  缓存键包括解析后的路径、大小、修改时间和预期 SHA-256。开始安装前会重新校验
  所选权重，再计算磁盘需求。

若磁盘空间不足，先释放空间，再点击**重新检查空间**，满足需求后即可下载。

## 生成契约

`comfyui` 视频协议使用 ComfyUI 原生节点：`UNETLoader`、`CLIPLoader`（`minimax`）、
两个 `VAELoader`、`MiniMaxH3ImageToVideo`、`BasicGuider`、`BasicScheduler`、
`KSamplerSelect`、`RandomNoise`、`SamplerCustomAdvanced`、`VAEDecode`、
`VAEDecodeAudio`、`CreateVideo`、`SaveVideo`。

轻量档支持文生视频与首尾帧，480P/768P、4–15 秒、24 fps。部署时选择 `r2v`
即可安装 `ref2va` 模型。界面默认勾选所有未安装的能力。任务已有 `externalTaskId`
时，适配器按该提示 ID 续查进度。如果历史记录已丢失，会明确报错，不会重复提交。

内存低于 48 GiB 时，进程管理器会关闭 pinned memory、异步卸载和中间缓存。
显存低于 10 GiB 时，H3 配方还会关闭 DynamicVRAM，以避免此前在 8 GB RTX 5060
上观察到的采样崩溃。`OPENDIRECTOR_LOCAL_H3_ARGS` 只向 H3 Lite 追加启动参数。

## 安装位置

安装弹窗里可以修改托管目录。「浏览」按钮会在 API 所在机器上打开 Windows 原生文件夹
选择窗口。更改路径时会先停止运行时，然后把模型目录（共享引擎和独立权重缓存不随目录移动）
迁移到所选的绝对路径，并记录到
`%LOCALAPPDATA%\OpenDirector\local-h3-root.json`，之后启动会继续使用该位置。
请选择空目录或新目录。目标不能与其他模型的目录、共享引擎目录或权重缓存重叠，
即使其他模型还未安装，也要避开其预留目录。请等生成任务结束后再迁移 H3。
迁移过程中提交的新 H3 请求会被拒绝，完成后可以重新提交。跨盘迁移时，
OpenDirector 会在复制完成并保存新路径后再移除原目录。安装目录内含 Windows
目录联接时无法跨盘迁移。

## 卸载

在能力弹窗里勾选已安装的能力即可卸载。其他已启用能力仍在使用的共享权重会保留。
例如，只有卸载文生视频、图生视频、首尾帧中的最后一项能力后，才会删除 `fl2va`
扩散模型。文本编码器与 VAE 等公共权重会保留，供以后重新安装使用。

移除部署会停止该服务并清除其能力绑定，保留共享引擎。旧版独立运行时会随部署移除。删除模型权重是独立选项。

## 端口冲突

H3 Lite 优先使用 `127.0.0.1:18188`。复用共享引擎进程前会核对模型缓存和用户目录
是否匹配当前部署。若其他程序占用了起始端口，会在之后的 30 个端口中选择空闲端口，
并更新连接地址。可用 `OPENDIRECTOR_LOCAL_H3_PORT` 修改 H3 的起始端口。

## 验证

从仓库根目录运行 H3 配方和共享引擎的 CPU 测试。这些测试用模拟环境检查 GPU 与进程行为。

```powershell
python -m pytest -q tests/python/canvas/test_local_h3.py tests/python/providers/test_comfy_shared.py
lint-imports
npm run check:i18n
node node_modules/typescript/bin/tsc --noEmit
```

在 Windows 上验证真实 GPU 生成时，先安装 H3 Lite 的文生视频能力，然后在相同账户、
运行时和权重路径下运行以下可选测试。

```powershell
$env:OPENDIRECTOR_LOCAL_H3_E2E = '1'
python -m pytest -q -rs tests/python/canvas/test_local_h3_gpu.py
```

该测试通过提供方适配器请求 640×384、2 秒、1 步的无参考图视频。请确认结果为通过且未跳过。
验证应用流程时，在工程内生成视频，保存 MP4 并用 `ffprobe` 检查。
[历史产物](local-h3/evidence/README.md) 记录的是此前的独立运行。

验证已装四个模型的 Windows 环境升级时，先记录引擎和权重路径、部署 ID 和文件哈希。
升级后分别启动四个模型，确认没有重新下载引擎或已有权重。用视频模型生成并检查一段视频，
再用每个图片模型各生成并检查一张图片。逐个停止模型并核对其余模型的状态。
在可丢弃的副本中逐个移除部署，确认共享引擎和其余部署仍可使用。

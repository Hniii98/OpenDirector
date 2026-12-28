# Local H3 runtime

On Windows, MiniMax H3 Lite and three image models share the official ComfyUI
0.49.0 NVIDIA portable build matching the Windows host architecture: x64
(`ComfyUI_windows_portable_nvidia.7z`, Python 3.13, PyTorch 2.14.1+cu130) or
ARM64 (`ComfyUI_windows_portable_nvidia_arm64.7z`, Python 3.14,
PyTorch 2.16.0.dev20261026+cu134). No system Git, Python or pip is required for
the desktop app.

The shared directory is `engines/comfyui-nvidia-{version}-{sha}` under the
local inference root. The last component uses the first 12 characters of the
portable archive’s SHA-256 digest. The file lock
`engines/.comfyui-portable-{version}.lock` protects setup and verification.
The installer releases it before downloading weights. Existing x64 standalone
installations keep their directories; Windows ARM64 leaves any existing
standalone x64 directory untouched, uses the architecture-keyed shared engine,
and reuses compatible weights.

Each recipe has its own process, port, `state.json`, `runtime.json`, inputs,
outputs, user settings and logs.

| Model | Recipe ID | Default port | Default directory |
| --- | --- | ---: | --- |
| MiniMax H3 Lite | `comfyui-h3-lite` | 18188 | `local-h3` |
| MOSS-Image-SFT | `moss-image-sft-comfyui` | 18288 | `local-moss-sft` |
| MiniMax-H3-Image | `comfyui-h3-image` | 18388 | `local-minimax-image` |
| Qwen-Image-2.1-Turbo | `comfyui-qwen-image-21-turbo` | 18488 | `local-qwen-image-21-turbo` |

[#856](https://github.com/ThinkFlowLab/OpenDirector/issues/856) · [#933](https://github.com/ThinkFlowLab/OpenDirector/issues/933) · [#714](https://github.com/ThinkFlowLab/OpenDirector/issues/714)

## Adding a ComfyUI model

Start in `packages/core/src/opendirector/local_comfyui/models/`. Keep the recipe
ID, model ID, weight revisions, workflow and sampling parameters together.
`h3_lite.py` uses a separate `h3_workflow.py` for the video graphs. For an
image model, bind the recipe to its installer and manager in `image_runtime.py`.
The common image classes in `image_base.py` depend only on shared services.

Register the deployment in `application/providers/local_engines.py` and adapt
generation requests and results in `integrations/comfyui.py`. Assign a separate
state directory and port. Run `lint-imports` to check that shared ComfyUI
services have no dependency on a model implementation.

## What gets installed

| Component | Source | Size |
| --- | --- | --- |
| ComfyUI NVIDIA portable | GitHub Releases or gh-proxy.com | ~2.06 GB download / ~4.6 GB extracted (x64), or ~1.90 GB download / ~4.1 GB extracted (ARM64) |
| App-local C++ runtime | Pinned `msvc-runtime 14.51.36231` from PyPI (`cp313-win_amd64` on x64, `cp314-win_arm64` on ARM64). Verify size and SHA-256. Extract three DLLs beside embedded Python on x64. On ARM64 also extract `vcomp140.dll` for PyTorch OpenMP support | ~2 MB (x64) or ~3.6 MB (ARM64) download |
| Diffusion model `minimax_h3_fl2va_pruned_w6a8` | `Comfy-Org/minimax-H3` on ModelScope | 15.98 GB |
| Text encoder `qwen3vl_32b_minimax_h3_nvfp4_awq` | ModelScope | 15.69 GB |
| Video VAE `minimax_h3_video_vae_int8_convrot` | ModelScope | 2.81 GB |
| Audio VAE `minimax_h3_audio_vae_fp32` | ModelScope | 0.61 GB |
| Turbo LoRA `minimax_h3_fl2v_turbo_8step_v1.0` | ModelScope | 1.96 GB |

New H3 installations store ModelScope weights under the inference account’s `~/.cache/huggingface/hub`. ComfyUI uses `diffusion_models/`, `text_encoders/`, `vae/` and `loras/` directly under this root. A manual selection in Settings takes precedence and uses its `hub` subfolder. Otherwise the overrides in priority order are `HF_HUB_CACHE`, `$HF_HOME/hub`, and `$XDG_CACHE_HOME/huggingface/hub`. Existing weights under `models/` are read-only fallbacks. New downloads always use the selected cache.

H3 checks `OPENDIRECTOR_LOCAL_H3_ROOT`, the saved installer location, and
`local-h3` under `OPENDIRECTOR_LOCAL_MODELS_ROOT` in that order. It falls back to
the project data subfolder `.opendirector/local-inference/local-h3`. Downloads are resumable and verified against the
pinned SHA-256 before a file is promoted out of its `.part` name.

MOSS-Image downloads race Hugging Face (and its configured mirror) against
ModelScope for each artifact using a real Range sample. The faster reachable
source wins. The source health cache records failed transfers. The next
source resumes the same `.part` file. ModelScope serves the same pinned
SHA-256 bytes from `Comfy-Org/MOSS-Image` and the archived lvladikov LoRA path.

## Inference engines

**Local models → Engines** manages the runtime separately from weights. A
deployment reuses a ready engine and downloads it only if needed. Deleting an
engine keeps model records, weights and private data. Stop all models using
that engine and wait for active deployments, jobs and downloads to finish
before deleting it.

Read `GET /api/local-models/frameworks` for available engines or
`GET /api/local-models?library=true` for the library, deployments and engines
together. Use `POST /api/local-models/frameworks/{id}/install` or
`POST /api/local-models/frameworks/{id}/remove` for engine operations.
The Windows ComfyUI engine ID is `comfyui-cuda`.

## H3 Lite requirements

- Windows x64 or Windows ARM64 with an NVIDIA GPU. The hardware check looks for
  at least 8 GiB of VRAM, 30 GiB of RAM and NVIDIA driver version 580 or later.
  The recommended configuration is 16 GiB of VRAM and 64 GiB of RAM.
  PyTorch supplies the CUDA libraries.
- For a fresh install, allow about 46.5 GiB for `t2v`, `i2v` and `flf2v`
  (34.5 GiB of weights plus a 12 GiB environment reserve). All four
  capabilities need about 63.2 GiB (51.2 GiB of weights).
- The initial download uses ModelScope, PyPI and GitHub Releases or a configured
  proxy. Generation then runs locally.

## Installing and running

1. Open **Settings → Model connections → Local models → Library**. Find
   **MiniMax H3 Lite** and choose **Set up model**.
2. Select the capabilities you need, check disk space and review the licenses.
   If you accept, check the box and choose **Download selected**.
3. After setup finishes, choose **Start model** on the model card. Select
   MiniMax H3 Lite on a video node to generate a video. Use **Stop model**
   when finished. Shutting down the API also stops the managed service.

Deployment registers the local video connection automatically, with
`protocol` set to `comfyui`, `modelId` to `minimax-h3-lite`, `connectionType`
to `self_hosted` and `authMode` to `none`. The picker disables this connection
while the service is stopped.

### Recipe API

The H3-specific CLI and HTTP routes have been retired. Use the OpenDirector
API with the prefix `/api/local-models/recipes/comfyui-h3-lite`. Send the
`X-OpenDirector-Request: 1` header and use JSON for request bodies.

| Method and path after the prefix | Purpose |
| --- | --- |
| `GET /setup` | Read `catalog`, `status` and installation progress in `status.install`. |
| `GET /hardware?capabilities=t2v,r2v` | Check hardware and get a per-volume `space` plan in bytes. Omitting the query selects the three frame capabilities. An empty `capabilities=` requests no new download and retains installed usage. |
| `POST /pick-folder` | Open the native Windows folder picker on the API host. |
| `PUT /root` | Change the H3 directory using an absolute `path` and a boolean `move` flag. |
| `POST /actions` | Deploy, start, restart, stop or remove the deployment. |
| `GET` at the prefix itself | Read the current `deployment`, including its ID and state. |

After accepting the licenses, send this body to `POST /actions` for text-to-video
and full reference.

```json
{"action":"deploy","acceptLicense":true,"capabilities":["t2v","r2v"]}
```

Deployment runs in the background. Wait for `deployment.installed` to be
`true` and check for an error before starting. Use the returned deployment ID
for subsequent actions. For H3 Lite a start request looks like this.

```json
{"action":"start","deploymentId":"comfyui-h3-lite"}
```

Use `stop` or `restart` with the same ID. To remove only the reference
capability, send `{"action":"remove","deploymentId":"comfyui-h3-lite","capabilities":["r2v"]}`.
The image recipes expose their space plans via
`GET /api/local-models/recipes/{recipe_id}/space`. MOSS accepts
`?accelerated=true` to include its acceleration adapter.

The managed ComfyUI server binds to loopback. Its client sends the per-start
`X-OpenDirector-Token` stored in `runtime.json` for protected requests. When
`runtime.json` is owned by another deployment sharing that root, the token is
stored in the current engine directory's `.runtime-<hash>.json` record. Health
checks remain readable without that token.

## Settings and capabilities

Choose **Details** on the model card to change installed capabilities.

- **Text to video**, **Image to video**, **First and last frames** share the
  `fl2va` diffusion model and the 8-step turbo LoRA.
- **Full reference** (`r2v`) downloads the `ref2va` diffusion model and its
  4-step LoRA, and unlocks reference mode in the video node.

The dialog shows hardware checks and progress for each capability. It counts
shared weights once. The space plan reports new downloads, long-term usage,
additional space needed at the install peak, cached bytes and any deficit on
each volume. Windows image models use the same measurements.

- Verified files and completed `.part` chunks reduce the download estimate.
  Only current, verified archives and resumable chunks reduce the runtime
  reserve. Incomplete extractions still need room for a replacement.
- A ready runtime contributes its actual size to long-term usage. It needs no
  extra installation space. The installer checks the engine volume and the
  weight cache volume separately when they differ.
- H3 hardware checks can reuse weight verification results in
  `%LOCALAPPDATA%/OpenDirector/verified-weights.json` or
  `~/.local/share/OpenDirector/verified-weights.json`. The cache key includes
  the resolved path, size, modification time and expected SHA-256. Installation
  verifies the selected weights again before calculating the required space.

If a volume has a deficit, free up space and choose **Recheck space** to
enable the download.

## Generation contract

The `comfyui` video protocol uses the stock ComfyUI nodes
`UNETLoader`, `CLIPLoader` (`minimax`), `VAELoader` (video and audio),
`MiniMaxH3ImageToVideo`, `BasicGuider`, `BasicScheduler`, `KSamplerSelect`,
`RandomNoise`, `SamplerCustomAdvanced`, `VAEDecode`, `VAEDecodeAudio`,
`CreateVideo`, `SaveVideo`.

The lite tier supports text-to-video and first/last frames at 480P and 768P,
4–15 seconds, 24 fps. Select `r2v` during deployment for the `ref2va` model.
The UI initially checks all missing capabilities. When a job has an
`externalTaskId`, the adapter reads that prompt's history. If the history is
gone, the job reports an error and does not submit another prompt.

Below 48 GiB of RAM the supervisor disables pinned memory, async offload and
the intermediate cache. On GPUs below 10 GiB of VRAM the H3 recipe also disables
dynamic VRAM. This avoids a sampling crash previously observed on an 8 GB
RTX 5060. `OPENDIRECTOR_LOCAL_H3_ARGS` appends launch arguments to H3 Lite only.

## Install location

The install dialog exposes the managed root. The Browse button opens the native
Windows folder picker on the API host. Changing the path stops the service and
moves the model directory to the chosen absolute path. The shared engine and
separate weight cache stay in place. OpenDirector saves the new path in
`%LOCALAPPDATA%\OpenDirector\local-h3-root.json` so later starts reuse it.
Choose an empty or new folder outside other model directories, the engine
directory and the weight cache. This includes locations reserved for models
you have yet to install. Wait for generation to finish before moving H3.
During the move, new H3 requests are rejected and can be submitted again
after it finishes. When changing drives, OpenDirector keeps the source until
the copy and the new setting are saved. A directory junction inside the
installation prevents a cross-drive move.

## Uninstalling

The capability dialog can also remove installed capabilities. Shared weights
stay while another enabled capability still needs them. For example, the
installer removes the `fl2va` diffusion model only after you remove the last
of `t2v`, `i2v` and `flf2v`. The common text encoder and VAEs remain available.

Removing a deployment stops its service and clears its enabled capabilities. Shared engines stay installed. A legacy private runtime is removed with its deployment. Weight deletion is optional.

## Port conflicts

H3 Lite prefers `127.0.0.1:18188`. To reuse a shared-engine process,
OpenDirector checks that its model cache and user directory match this
deployment. If the base port belongs to another program, it looks for a free
port among the next 30 and updates the connection. Set
`OPENDIRECTOR_LOCAL_H3_PORT` to change the H3 base port.

## Validation

From the repository root, run the CPU checks for the H3 recipe and shared
engine. These tests use fixtures for GPU and process behavior.

```powershell
python -m pytest -q tests/python/canvas/test_local_h3.py tests/python/providers/test_comfy_shared.py
lint-imports
npm run check:i18n
node node_modules/typescript/bin/tsc --noEmit
```

For a real GPU check on Windows, install the H3 Lite text-to-video capability
first. Run the following opt-in test under the same account with the same
runtime and weight paths.

```powershell
$env:OPENDIRECTOR_LOCAL_H3_E2E = '1'
python -m pytest -q -rs tests/python/canvas/test_local_h3_gpu.py
```

This provider test requests a 640×384, two-second, one-step video without
reference images. Check that it passed and did not skip. For an application
test, generate a video from a project, save the MP4 and inspect it with
`ffprobe`. The [historical outputs](local-h3/evidence/README.md) describe
different runs.

To check an upgrade on an existing four-model Windows installation, record
the engine and weight paths, deployment IDs and file hashes before upgrading.
Check that each model starts without downloading the engine or cached weights.
Generate and inspect one H3 Lite video and an image from each image model.
Stop each model individually and check the others' status. In a disposable copy, remove one
deployment at a time and verify that the shared runtime and remaining
deployments still work.

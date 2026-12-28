# <img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/d5e67bb68f953861d591d3206344b046f3936b79/plugins/deepseek-harness/icon-64.png" width="32" height="32" alt="" /> OpenDirector

## Edit video with DeepSeek

**“I replaced the third shot. Keep my take and cut the opening to two seconds.”**

OpenDirector is an open-source video editor. Ask DeepSeek Harness (DSH) to make a rough cut from your footage. Pick a take on the OpenDirector canvas, adjust the timing on the timeline, then save. Back in chat, ask DSH to read your changes and keep editing the same project.

In DeepSeek Harness Desktop, open **Plugins → Add plugin**, enter `dsh-opendirector`, then select **Install**.

[Watch the six-shot film](https://thinkflowlab.github.io/OpenDirector/en/#film) · [Watch the demo](https://thinkflowlab.github.io/OpenDirector/en/#promo) · [中文](https://github.com/ThinkFlowLab/OpenDirector/blob/main/plugins/deepseek-harness/README.md)

[![The OpenDirector canvas for We Can Still Win shows the script, six shots, the timeline, and a preview of the film](https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/d5e67bb68f953861d591d3206344b046f3936b79/docs/guides/assets/dota2-short-film-canvas.jpg)](https://thinkflowlab.github.io/OpenDirector/en/#film)

The team behind *We Can Still Win* generated six shots with FastH3 and edited them in OpenDirector. [See the script and how the team made the film](https://thinkflowlab.github.io/OpenDirector/en/guides/creative-harness/)

## Which service should I choose?

Open **OpenDirector** in the DSH sidebar. If you see your projects or “No projects in this workspace,” you’re connected. Select **Back to chat**. Otherwise, open the service menu and choose one option.

| Your setup | What to do |
| --- | --- |
| You already use the desktop app | Select **Desktop app**. Choose **Connect** if it’s running, or turn on the switch to start it. |
| You’re starting from DSH on a new computer | Select **Background service → Install and start**. If it’s already installed, connect or turn on the switch. |
| Your projects live on a NAS or server | Select **Remote service**, enter an authorized HTTPS or local tunnel address and select **Connect**. Chat also needs the OpenDirector CLI on the device running DSH. |

On Windows x64 and Apple silicon Macs, setup can install missing background service dependencies. You can also choose **Desktop app → Download and install**. If a service already occupies your workspace, connect to it.

<details>
<summary>See where to install the plugin in DSH</summary>

![The Add plugin dialog in DeepSeek Harness Desktop with dsh-opendirector entered](https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/3a198ba61cbc3754e6afb5e4da87ca9735269760/docs/guides/assets/dsh-plugin-install.jpg)

</details>

## Try a first prompt

Both paths start without a video generation model. DSH needs a working chat model and permission to use tools. If OpenDirector shows a welcome screen, follow the prompts to connect an assistant. Substitute your own project names below.

### I have footage and want a 15-second teaser

No project yet? Ask DSH to “Create an OpenDirector project called Trip.” Open it from the sidebar. Drag your clips onto the canvas, wait for the project to save, then return to DSH.

> Find my “Trip” project and list the clip names and durations. Plan a 15-second cut around departure, the journey and arrival. Give me the source in and out points for each clip. Ask about any shots you can’t identify. Leave the project unchanged for now.

Once you approve the plan, send this follow-up.

> Create a new timeline called “Trip teaser” and arrange the clips according to our plan. Keep the original timeline and source files intact. Report the actual duration and clip order.

Check the cuts and sound on the timeline, then export an MP4 when you’re happy with the edit.

### I have an idea for a coffee ad

> Plan a 15-second café ad, from opening the door in the morning to a customer’s first sip. Give me five three-second shots. List each shot number, visual and sound in chat and wait for approval. Don’t generate images or video.

Turn the plan into cards you can edit.

> I approve this version. Create a project called “Corner Café”. Put each shot on its own editable text card on the canvas. Include the shot number and duration in each title. Arrange the cards in a row, use text only and give me the project ID when done.

Use **Search projects** in the sidebar to find “Corner Café” by name or ID. Open it and look for five text cards. Change the third to “Coffee pours into a clear glass. Ice clinks.” Wait for the save confirmation.

### Hand your edit back to DSH

> Read the “Corner Café” canvas again. Tell me what the third card says now. Keep my edit and suggest two endings that fit the new shot. Wait before changing the project.

Pick an ending and ask DSH to update the cards. When you’re ready to generate footage, configure a video model in **Settings → Model connections** in OpenDirector. Try one shot before generating the rest. Cloud providers may charge for calls. Local models depend on your platform and hardware.

## What else can I make?

In this demo, we used HappyWan Edit to replace three characters in a 45-second excerpt from *Tamako Market*. Select an image to compare the original and edited frames. The posters are in Chinese.

<a href="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-02.png"><img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-02.png" width="48%" alt="Single and two-character shots from Tamako Market before and after replacement" /></a>
<a href="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-03.png"><img src="https://raw.githubusercontent.com/ThinkFlowLab/OpenDirector/main/plugins/deepseek-harness/assets/v0.1.9/page-03.png" width="48%" alt="Three character references in the replacement workshop" /></a>

<details>
<summary>Find a shot for character replacement with DSH</summary>

> Check the timeline of my existing café ad and list the timecodes where the owner appears. I want to replace the owner with the person in my reference photo only in the opening shot. Find the source clip for me.

Open the [Character Replacement Workshop](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/character-workshop.md), select the shot and the person to replace, and add your reference photo. Preview the result before choosing which take to keep.

</details>

- **Video models** · HappyWan, Kling 4.5 Preview, Seedance 2.6, MAGI-2 and Meta Muse Video 2
- **Edit existing video.** Reshoot part of a scene, remove subtitles, or extend a clip with FastH3 running on vLLM-Omni.
- **Generate media locally.** Connect [ComfyUI or vLLM-Omni](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/local-models.md) to create visuals, music, and voiceovers.
- **Edit across devices.** Run OpenDirector on a NAS or Linux server with [Docker](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/docker.md) and connect to it from DSH.

## Setup and connection help

<details>
<summary>What does setup install? What if it stalls?</summary>

Setup installs the background service from PyPI. Windows x64 and Apple silicon Macs download missing tools (uv, Python 3.12, FFmpeg and ffprobe) without changing the system PATH. Other platforms need uv, FFmpeg and ffprobe installed in advance.

Before setup, the panel shows the latest compatible background service version. The version also appears beside the installation progress. If the lookup fails, select **Check again** or start the installation to retry.

When installing the background service, reopen the panel to see the current stage and last progress time. After two minutes without a stage change, check the network and disk space. Wait for the operation to finish before retrying. After a failure, **Review desktop app** shows the alternative before you install or connect. Switching leaves projects in place.

</details>

<details>
<summary>Download sources and installer verification</summary>

Both installers read `~/.opendirector/.opendirector/local-inference/download-sources.toml` or the equivalent file in your local inference directory. Each task selects one source per category before its first transfer. The default and `prefer-mirrors` select the fastest responsive mirror or the official source if none respond. Use `custom` to use your lists and original sources, or `official-only` to disable mirrors. Invalid settings select official sources only.

Use `pypi` for uv and locked package files, `pip` for version lookup and dependency resolution, `python` for the interpreter, and `github` for media tools. The plugin adds TUNA and Aliyun indexes, npmmirror Python distributions, and the gh-proxy.com media download proxy by default. Each custom list replaces the defaults for that category. Mirrors see your requests. Use trusted indexes because they supply package versions and hashes. The plugin pins SHA-256 hashes for uv and the media tools.

Desktop release discovery and downloads follow the same policy regardless of interface language. AtomGit and GitHub are available by default. Custom GitHub proxies can serve installer bytes. Only publisher checksums are accepted. Official-only and custom proxy setups require GitHub access for verification.

</details>

<details>
<summary>Can’t find an existing project?</summary>

DSH looks for a running OpenDirector service in the same workspace first. The desktop app and background service share projects in `~/.opendirector` by default. Each has its own Python environment. You can install both. If the other service occupies the workspace, connect to it explicitly or stop it before starting the selected service.

Enter part of a name or ID in **Search projects** and select a result to open the canvas. Start a new DSH chat after switching workspaces. Jobs on the previous service keep running.

> Find projects with “Café” in the name. List their names and IDs, most recently modified first. Leave the projects closed.

Set `OPENDIRECTOR_ROOT` to your workspace before starting DSH. Earlier installations used `$DSH_HOME/opendirector-connector/workspace`, which defaults to `~/.dsh/opendirector-connector/workspace`. Switching workspaces leaves your projects in place.

</details>

<details>
<summary>Disconnect, stop, uninstall, or upgrade the background service or Desktop</summary>

The service keeps running when you select **Disconnect DSH** or quit DSH. To stop a service that DSH started, wait for jobs to finish, then turn off the background service switch and confirm. If you started the service outside DSH, stop it in the app or terminal you used to start it.

**Restart** stops the original process first. Connecting does not grant control. When an external Desktop app is connected only, the panel explains that you have connection access only and offers **Restart desktop app**; confirming manages the app first and then restarts it, while cancelling sends no request and does not take over. To control a Desktop instance launched elsewhere separately, confirm **Manage desktop app**. After an interruption, check the current state before retrying.

To remove a background service installed by DSH, turn it off and select **Uninstall background service**. Check the version, then select **Uninstall**. DSH removes only that runtime and keeps your projects, media, and settings.

The service menu shows available updates. Wait for jobs to finish, then select **Upgrade now**. For installs and upgrades, DSH resolves the version using the configured indexes. Downloads follow the workspace mirror policy in `download-sources.toml`. A failed transfer stops the task. Retry to select a source again.

When DSH can verify the Desktop installation, select **Desktop app** and use its switch to start and connect. Closing the window only hides Desktop. Disconnecting leaves it running. Quit stops Desktop and its service. Restart quits the original process first, starts a new instance, and tries to restore an existing Desktop connection. To quit or restart, save your work, wait for jobs to finish, then click the switch and choose **Quit** or **Restart**. Once managed, you can also choose **Restart desktop app** directly from the service bar and confirm; cancelling leaves the app running. Once Desktop has quit, select **Uninstall desktop app** and confirm to remove the app. These controls also apply to copies you installed or opened yourself. Your projects, media, and settings stay in place.

Older Windows Desktop versions may require **Ctrl+Q** to finish quitting. Refresh DSH after the app exits.

Both installations stay off when updated while stopped. Follow the quit prompt when updating a running Desktop instance. On Windows, use **Ctrl+Q**. Connect any drive containing your custom project folder before uninstalling so DSH can verify its location.

</details>

[Make your first short film](https://github.com/ThinkFlowLab/OpenDirector/blob/main/docs/guides/user-guide.md) · [OpenDirector website](https://thinkflowlab.github.io/OpenDirector/en/) · [GitHub](https://github.com/ThinkFlowLab/OpenDirector)

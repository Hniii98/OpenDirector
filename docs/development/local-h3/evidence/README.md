# Local H3 output evidence

These files document the historical MiniMax H3 runs in PR #743. They predate
the shared ComfyUI runtime. The original settings and lifecycle screenshots
are in `../screenshots/`. The poster frames come from these two videos.

| File | Run | Duration | Streams | SHA-256 |
| --- | --- | ---: | --- | --- |
| `app-pipeline-864x480-5s.mp4` | App command pipeline, first/last-frame path, 864×480, 5 s target, 8 steps, 124 frames | 5.167 s | H.264 864×480 24 fps + AAC | `f587c9133b8041875e80864233d7b63c9525324307d0224351ddca19fcfa1717` |
| `reference-640x384-2s.mp4` | Universal-reference path, 640×384, 2 s target, 1 step, 1 reference image | 2.333 s | H.264 640×384 24 fps + AAC | `6364dfc885988fe78cc116b2eec4575959341bcf776e022ae29c86207d16888a` |

## Run details

- `app-pipeline-864x480-5s.mp4` was produced through the application command
  pipeline on 2026-12-07 (`generation.submit` accepted, job
  `3e849a19-cfb2-5295-ac6a-99c70bafb193`, asset
  `a086b116-e674-5f97-8b4e-49a779463fcd`). ComfyUI reported
  `Prompt executed in 00:33:10` for that job.
- `reference-640x384-2s.mp4` was produced by the provider adapter on
  2026-12-07 with a generated 512×512 reference image; ComfyUI prompt
  `ae0caa5f-2270-425a-90c5-f2dcc5c3d830`, 1 step.
- Both runs used the managed `minimax-h3-lite` runtime (8 GB RTX 5060 Laptop,
  32 GB RAM) and the W6A8 weights from ModelScope.

## Check the current version

Follow the [local H3 setup guide](../../local-h3-runtime.md) to install and
start MiniMax H3 Lite. In a project, select this model on a video node and
generate a five-second clip at 480P, 16∶9. To exercise full reference,
install `r2v`, select reference mode and add a reference image. Save the new
job IDs and output files separately from the historical examples.

For an independent provider check, install `t2v` and run this test from the
repository root. It requests a 640×384, two-second, one-step clip without
reference images, so it does not exercise the historical reference case.

```powershell
$env:OPENDIRECTOR_LOCAL_H3_E2E = '1'
python -m pytest -q -rs tests/python/canvas/test_local_h3_gpu.py
```

## Verify the historical files

Run these commands from this evidence directory.

```powershell
Get-ChildItem -Filter *.mp4 | ForEach-Object {
    ffprobe -v error -show_entries format=duration,size:stream=codec_name,width,height,r_frame_rate -of json $_.FullName
    Get-FileHash $_.FullName -Algorithm SHA256
}
```

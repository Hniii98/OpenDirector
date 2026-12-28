"""Pinned ComfyUI H3 Image weights and native editing graph."""
from opendirector.local_download_sources import ORIGINS
from opendirector.local_comfyui.catalog import Artifact

MODEL_ID = 'MiniMaxAI/MiniMax-H3-Image'
RECIPE_ID = 'comfyui-h3-image'
REVISION = 'bacff39403ac8e4a4cb6e34d5a130455b3da3bf2'
PORT = 18388
FOLDER = 'local-minimax-image'
CAPABILITIES = ('t2i', 'i2i')
DIFFUSION = Artifact('diffusion_models/minimax_h3_image_pruned_w4a8.safetensors',
                     12_549_794_530, '517cc19b85348386f4df7c806dce80d839d0899e7cdaa3e1dbb09de964381dbb')
TEXT_ENCODER = Artifact('text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors',
                        27_141_342_152, 'bc2ced0fbea64757fa9acddccfc0b3f4819d1dcf1da6c124d690d368be283923')
VAE = Artifact('vae/minimax_h3_image_vae_fp16.safetensors',
               1_168_505_312, 'd80e9c2e5cfc9844869961ff5a58c9a9e52182df6bfb30b26018dd7f348721af')
ARTIFACTS = (DIFFUSION, TEXT_ENCODER, VAE)


def url(artifact: Artifact) -> str:
    return f"{ORIGINS['huggingface']}/Comfy-Org/MiniMax-H3-Image/resolve/{REVISION}/{artifact.path}"


def sampling() -> dict:
    return dict(memoryProfile='w4a8-int8', num_inference_steps=6, guidance_scale=1.0,
                sampler='euler', scheduler='simple', revision=REVISION)


def workflow(prompt: str, width: int, height: int, seed: int, images: list[str]) -> dict:
    params = sampling()
    conditioning = dict(clip=['2', 0], vae=['3', 0], prompt=prompt, width=width, height=height)
    graph = {
        '1': dict(class_type='UNETLoader', inputs=dict(unet_name=DIFFUSION.filename, weight_dtype='default')),
        '2': dict(class_type='CLIPLoader', inputs=dict(clip_name=TEXT_ENCODER.filename, type='minimax')),
        '3': dict(class_type='VAELoader', inputs=dict(vae_name=VAE.filename)),
        '4': dict(class_type='MiniMaxH3ImageConditioning', inputs=conditioning),
        '5': dict(class_type='ConditioningZeroOut', inputs=dict(conditioning=['4', 0])),
        '6': dict(class_type='KSampler', inputs=dict(
            model=['1', 0], positive=['4', 0], negative=['5', 0], latent_image=['4', 1],
            seed=seed, steps=params['num_inference_steps'], cfg=params['guidance_scale'],
            sampler_name=params['sampler'], scheduler=params['scheduler'], denoise=1.0)),
        '7': dict(class_type='VAEDecode', inputs=dict(samples=['6', 0], vae=['3', 0])),
        '8': dict(class_type='SaveImage', inputs=dict(images=['7', 0], filename_prefix='OpenDirector')),
    }
    for index, filename in enumerate(images, 1):
        key = str(8 + index)
        graph[key] = dict(class_type='LoadImage', inputs=dict(image=filename))
        conditioning[f'images.image_{index}'] = [key, 0]
    return graph

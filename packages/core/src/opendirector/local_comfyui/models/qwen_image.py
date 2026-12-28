"""Pinned Qwen-Image-2.1-Turbo weights and ComfyUI editing graph."""
from opendirector.domain.providers.local_models import QWEN_COMFY_MAX_IMAGES
from opendirector.local_download_sources import ORIGINS
from opendirector.local_comfyui.catalog import Artifact

MODEL_ID = 'Qwen/Qwen-Image-2.1-Turbo'
RECIPE_ID = 'comfyui-qwen-image-21-turbo'
REVISION = 'aacf31a6d48e707f352ecba714cee0680da3479b'
LICENSE = 'https://huggingface.co/Qwen/Qwen-Image-2.1-Turbo/blob/main/LICENSE'
START_TIMEOUT = 480.0
PORT = 18488
FOLDER = 'local-qwen-image-21-turbo'
CAPABILITIES = ('t2i', 'i2i')

DIFFUSION = Artifact('diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors',
                     7_256_787_829, '8144a0182964aa8403ad6dbc011db837304167d235161b9aabaa8532e967314c')
TEXT_ENCODER = Artifact('text_encoders/qwen3vl_8b_int8_convrot.safetensors',
                        9_350_798_360, '8bfd0f6e12abf2d2d697ecc888e5e90b0d6741d6708f05799f53afa560452e8f')
VAE = Artifact('vae/qwen_image_2.1_vae_bf16.safetensors',
               675_509_688, 'bb21f7473051e1ac368515dd3f2e15cd44d7a11748ee8823e1ddca3e4876b7c9')
ARTIFACTS = (DIFFUSION, TEXT_ENCODER, VAE)

SIGMAS = (1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0.0)


def url(artifact: Artifact) -> str:
    return f"{ORIGINS['huggingface']}/Comfy-Org/Qwen-Image-2.1/resolve/{REVISION}/{artifact.path}"


def sampling() -> dict:
    return dict(memoryProfile='int8-convrot', num_inference_steps=len(SIGMAS) - 1, guidance_scale=1.0,
                sampler='euler', sigmas=list(SIGMAS), revision=REVISION)


def workflow(prompt: str, width: int, height: int, seed: int, images: list[str]) -> dict:
    if len(images) > QWEN_COMFY_MAX_IMAGES:
        raise ValueError('Too many Qwen image references')
    params = sampling()
    conditioning = dict(clip=['2', 0], prompt=prompt, negative_prompt='', resolution=1024)
    graph = {
        '1': dict(class_type='UNETLoader', inputs=dict(unet_name=DIFFUSION.filename, weight_dtype='default')),
        '2': dict(class_type='CLIPLoader', inputs=dict(clip_name=TEXT_ENCODER.filename, type='qwen_image')),
        '3': dict(class_type='VAELoader', inputs=dict(vae_name=VAE.filename)),
        '4': dict(class_type='TextEncodeQwenImage21', inputs=conditioning),
        '5': dict(class_type='QwenImage21Cache', inputs=dict(model=['1', 0], device='auto', dtype='default')),
        '6': dict(class_type='CFGGuider', inputs=dict(
            model=['5', 0], positive=['4', 0], negative=['4', 1], cfg=params['guidance_scale'])),
        '7': dict(class_type='RandomNoise', inputs=dict(noise_seed=seed)),
        '8': dict(class_type='KSamplerSelect', inputs=dict(sampler_name=params['sampler'])),
        '9': dict(class_type='ManualSigmas', inputs=dict(sigmas=', '.join(map(str, params['sigmas'])))),
        '10': dict(class_type='EmptyLatentImage', inputs=dict(width=width, height=height, batch_size=1)),
        '11': dict(class_type='SamplerCustomAdvanced', inputs=dict(
            noise=['7', 0], guider=['6', 0], sampler=['8', 0], sigmas=['9', 0], latent_image=['10', 0])),
        '12': dict(class_type='VAEDecode', inputs=dict(samples=['11', 0], vae=['3', 0])),
        '13': dict(class_type='SaveImage', inputs=dict(images=['12', 0], filename_prefix='OpenDirector')),
    }
    if images:
        conditioning['vae'] = ['3', 0]
    for index, filename in enumerate(images, 1):
        key = str(13 + index)
        graph[key] = dict(class_type='LoadImage', inputs=dict(image=filename))
        conditioning[f'images.image_{index}'] = [key, 0]
    return graph

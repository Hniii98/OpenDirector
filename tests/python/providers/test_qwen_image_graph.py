import pytest

from opendirector.local_comfyui.models import qwen_image


pytestmark = pytest.mark.cpu


@pytest.mark.parametrize('count', [0, 1, 10])
def test_qwen_image_turbo_graph(count):
    files = [f'uploaded-{n}.png' for n in range(count)]
    prompt = 'A watercolor' if not count else 'Turn <image1> into a watercolor'
    graph = qwen_image.workflow(prompt, 2400, 1792, 8675309, files)

    def inputs(link, kind):
        node = graph[link[0]]
        assert node['class_type'] == kind
        return node['inputs']

    save, = [n['inputs'] for n in graph.values() if n['class_type'] == 'SaveImage']
    decoder = inputs(save['images'], 'VAEDecode')
    sampler = inputs(decoder['samples'], 'SamplerCustomAdvanced')
    assert inputs(sampler['latent_image'], 'EmptyLatentImage') == dict(width=2400, height=1792, batch_size=1)
    assert inputs(sampler['noise'], 'RandomNoise')['noise_seed'] == 8675309
    assert inputs(sampler['sampler'], 'KSamplerSelect')['sampler_name'] == 'euler'
    schedule = inputs(sampler['sigmas'], 'ManualSigmas')['sigmas']
    assert [float(s) for s in schedule.split(',')] == qwen_image.sampling()['sigmas'] == [
        1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0.0,
    ]
    guider = inputs(sampler['guider'], 'CFGGuider')
    assert guider['cfg'] == 1
    assert guider['negative'] == [guider['positive'][0], 1]
    assert guider['positive'][1] == 0
    cache = inputs(guider['model'], 'QwenImage21Cache')
    encoder = inputs(guider['positive'], 'TextEncodeQwenImage21')
    assert encoder['prompt'] == prompt and encoder['negative_prompt'] == ''
    assert inputs(encoder['clip'], 'CLIPLoader')['type'] == 'qwen_image'
    weights = [inputs(cache['model'], 'UNETLoader')['unet_name'],
               inputs(encoder['clip'], 'CLIPLoader')['clip_name'],
               inputs(decoder['vae'], 'VAELoader')['vae_name']]
    assert weights == [artifact.filename for artifact in qwen_image.ARTIFACTS]
    assert weights[0] == 'qwen_image_2.1_turbo_int8_convrot.safetensors'
    assert encoder.get('vae') == (decoder['vae'] if files else None)
    assert [inputs(encoder[f'images.image_{i}'], 'LoadImage')['image'] for i in range(1, count + 1)] == files
    assert sum(n['class_type'] == 'LoadImage' for n in graph.values()) == count


def test_qwen_image_rejects_extra_references():
    with pytest.raises(ValueError):
        qwen_image.workflow('Edit <image1>', 1024, 1024, 42, ['image.png'] * 11)

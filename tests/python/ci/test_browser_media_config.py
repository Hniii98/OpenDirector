from pathlib import Path
import re

import pytest
import yaml


pytestmark = [pytest.mark.cpu, pytest.mark.ready]
ROOT = Path(__file__).resolve().parents[3]
BROWSER_JOBS = {
    '.github/workflows/release-checks.yml': ('browser',),
    '.github/workflows/nightly.yml': ('browser-extended', 'browser-production'),
}


def browser_jobs():
    for workflow, names in BROWSER_JOBS.items():
        jobs = yaml.safe_load((ROOT / workflow).read_text(encoding='utf-8'))['jobs']
        for name in names:
            yield workflow, name, jobs[name]


def test_browser_jobs_use_linux_media_before_dependency_install():
    for workflow, name, job in browser_jobs():
        steps = job['steps']
        media_steps = [
            index for index, step in enumerate(steps)
            if step.get('uses') == './.github/actions/linux-media'
        ]
        assert len(media_steps) == 1, f'{workflow} {name} must use linux-media once'
        media = steps[media_steps[0]]
        assert media.get('name') == 'Ensure browser media tools'
        install_steps = [
            index for index, step in enumerate(steps)
            if step.get('name') == 'Install locked dependencies'
        ]
        assert install_steps, f'{workflow} {name} must install dependencies'
        assert media_steps[0] < min(install_steps)
        assert all(
            step.get('uses') != './.github/actions/browser-media'
            for step in steps
        )


def test_fixed_archive_browser_media_mechanism_is_removed():
    assert not (ROOT / '.github/actions/browser-media').exists()
    assert not (ROOT / 'scripts/ci/ensure-browser-media.sh').exists()
    for path in list((ROOT / '.github/workflows').glob('*.yml')) + list(
        (ROOT / '.github/actions').rglob('*.yml')
    ):
        assert 'browser-media' not in path.read_text(encoding='utf-8'), path


def test_linux_media_verifies_ffmpeg_ffprobe_libx264_and_sha256():
    action = yaml.safe_load(
        (ROOT / '.github/actions/linux-media/action.yml').read_text(encoding='utf-8')
    )
    scripts = '\n'.join(
        step.get('run', '') for step in action['runs']['steps']
    )
    assert 'packages=(ffmpeg)' in scripts
    assert 'Acquire::ForceHash=SHA256' in scripts
    assert re.search(r'sha256sum\s+(?:-c|--check)', scripts)
    assert 'ffmpeg -version' in scripts
    assert 'ffprobe -version' in scripts
    assert "ffmpeg -hide_banner -encoders 2>&1 | grep 'libx264 '" in scripts


def test_ci_config_does_not_reintroduce_rotating_ffmpeg_builds_assets():
    paths = [
        path for path in (ROOT / '.github').rglob('*') if path.suffix in {'.yml', '.yaml'}
    ] + [path for path in (ROOT / 'scripts/ci').rglob('*') if path.is_file()]
    assert paths
    for path in paths:
        text = path.read_text(encoding='utf-8', errors='ignore')
        assert 'FFmpeg-Builds/FFmpeg-Builds' not in text, path
        assert not re.search(r'autobuild-\d{4}-\d{2}-\d{2}', text), path

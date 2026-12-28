"""Detect speech on the clock of the prepared workshop clip."""

import subprocess
import sys
import sysconfig


def _allow_numpy_vad_fallback() -> bool:
    return sys.platform == 'win32' and sysconfig.get_platform().lower() == 'win-arm64'


def _numpy_speech_intervals(pcm: bytes, frame_bytes: int, sample_rate: int, frame_ms: int, duration: float):
    import numpy as np

    step_n = frame_bytes // 2
    usable = len(pcm) // frame_bytes * step_n
    if usable == 0:
        return []
    frames = np.frombuffer(pcm[:usable * 2], dtype='<i2').astype(np.float32).reshape(-1, step_n) / 32768.0
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    floor = float(np.percentile(rms, 15)) if len(rms) >= 5 else 0.0
    peak = float(np.percentile(rms, 90)) if len(rms) >= 5 else floor
    energy_thresh = 0.001 if peak <= floor * 2.5 else max(0.001, floor * 2.2)

    freqs = np.fft.rfftfreq(step_n, d=1.0 / sample_rate)
    power = np.abs(np.fft.rfft(frames * np.hanning(step_n).astype(np.float32), axis=1)) ** 2
    voice = power[:, (freqs >= 100.0) & (freqs <= 3800.0)]
    voice_sum = np.sum(voice, axis=1)
    voice_ratio = voice_sum / (np.sum(power, axis=1) + 1e-12)
    flat_band = power[:, (freqs >= 150.0) & (freqs <= 3600.0)] + 1e-12
    flatness = np.exp(np.mean(np.log(flat_band), axis=1)) / np.mean(flat_band, axis=1)
    top3_ratio = np.sum(np.sort(voice, axis=1)[:, -3:], axis=1) / (voice_sum + 1e-12)
    flags = (rms >= energy_thresh) & (voice_ratio >= 0.60) & (flatness >= 0.001) & (flatness <= 0.35) & (top3_ratio <= 0.90)

    mag = np.sqrt(voice)
    norm_mag = mag / (np.sum(mag, axis=1, keepdims=True) + 1e-12)
    if len(norm_mag) >= 5:
        padded = np.pad(norm_mag, ((2, 2), (0, 0)), mode='edge')
        cs = np.vstack([np.zeros((1, padded.shape[1]), dtype=np.float32), np.cumsum(padded, axis=0)])
        smoothed = (cs[5:] - cs[:-5]) / 5.0
    else:
        smoothed = norm_mag

    intervals = []
    for index, is_speech in enumerate(flags):
        if not is_speech:
            continue
        start_ms, end_ms = index * frame_ms, (index + 1) * frame_ms
        if intervals and start_ms - intervals[-1][1] <= 100:
            intervals[-1][1] = end_ms
        else:
            intervals.append([start_ms, end_ms])

    result = []
    for start_ms, end_ms in intervals:
        if end_ms - start_ms < 180:
            continue
        i0, i1 = start_ms // frame_ms, end_ms // frame_ms
        seg_sm, seg_rms = smoothed[i0:i1], rms[i0:i1]
        lag = min(5, max(1, len(seg_sm) - 1))
        spec_mod = float(np.mean(0.5 * np.sum(np.abs(seg_sm[lag:] - seg_sm[:-lag]), axis=1))) if len(seg_sm) > lag else 0.0
        rms_cv = float(np.std(seg_rms) / (np.mean(seg_rms) + 1e-12))
        if spec_mod >= 0.08 or rms_cv >= 0.22:
            result.append((start_ms / 1000, min(end_ms / 1000, duration)))
    return result


def speech_intervals(clip, duration):
    try:
        import webrtcvad
    except ModuleNotFoundError:
        if not _allow_numpy_vad_fallback():
            raise
        webrtcvad = None

    sample_rate, frame_ms = 16000, 20
    frame_bytes = sample_rate * frame_ms // 1000 * 2
    decoded = subprocess.run(
        ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-i', str(clip),
         '-map', '0:a:0?', '-vn', '-sn', '-dn', '-ac', '1', '-ar', str(sample_rate),
         '-af', 'aresample=async=1:first_pts=0', '-t', str(duration), '-f', 's16le', 'pipe:1'],
        capture_output=True, timeout=30,
    )
    if decoded.returncode and b'does not contain any stream' in decoded.stderr:
        return []
    decoded.check_returncode()
    pcm = decoded.stdout
    if webrtcvad is None:
        return _numpy_speech_intervals(pcm, frame_bytes, sample_rate, frame_ms, duration)
    detector = webrtcvad.Vad(3)
    intervals = []
    for index, offset in enumerate(range(0, len(pcm) - frame_bytes + 1, frame_bytes)):
        if not detector.is_speech(pcm[offset:offset + frame_bytes], sample_rate):
            continue
        start_ms = index * frame_ms
        end_ms = start_ms + frame_ms
        if intervals and start_ms - intervals[-1][1] <= 100:
            intervals[-1][1] = end_ms
        else:
            intervals.append([start_ms, end_ms])
    return [(start / 1000, min(end / 1000, duration)) for start, end in intervals if end - start >= 180]

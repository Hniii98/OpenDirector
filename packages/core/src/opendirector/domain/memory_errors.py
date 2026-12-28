"""Stable media-observation diagnostics shared by business and presentation boundaries."""
from opendirector.domain.projects import ProjectError

OBSERVATION_MESSAGES = {
    'observation_context_missing': (
        '缺少当前会话上下文，无法记录媒体观察。',
        'The current conversation context is unavailable, so the media observation was not recorded.',
    ),
    'observation_context_invalid': (
        '当前会话标识无效，无法记录媒体观察。',
        'The current conversation identity is invalid, so the media observation was not recorded.',
    ),
    'observation_config_unavailable': (
        '无法确定当前模型配置指纹，媒体观察未记录。',
        'The current model configuration fingerprint is unavailable, so the media observation was not recorded.',
    ),
    'observation_asset_mismatch': (
        '观察必须引用当前工程中精确匹配的素材版本（AssetRef 已过期、不存在或类型不符）。',
        'An observation must reference the exact asset revision in this project. The AssetRef is stale, missing, or has the wrong kind.',
    ),
    'observation_unknown': (
        '没有找到当前会话中对应的媒体观察记录。',
        'The media observation was not found in the current conversation.',
    ),
    'observation_stale': (
        '媒体观察引用的素材版本或模型配置已过期，无法确认。',
        'The media observation references a stale asset revision or model configuration and cannot be confirmed.',
    ),
    'observation_suppressed': (
        '该媒体观察已被用户删除或抑制，无法恢复。',
        'This media observation was deleted or suppressed by the user and cannot be restored.',
    ),
}


def observation_error_message(code: str, language: str | None) -> str | None:
    messages = OBSERVATION_MESSAGES.get(code)
    if messages is None:
        return None
    english = (language or '').lower().startswith('en')
    return messages[1 if english else 0]


def observation_error(code: str, status: int = 409) -> ProjectError:
    return ProjectError(OBSERVATION_MESSAGES[code][0], status, code=code)

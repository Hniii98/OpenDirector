"""Interpret Codex CLI diagnostics without copying credentials into replies or traces."""
import re

from opendirector.domain.projects import ProjectError


def classify(error: object) -> str | None:
    code = error.get('code') if isinstance(error, dict) else None
    if code in ('invalid_api_key', 'authentication_failed', 'token_expired', 'invalid_token'):
        return 'agent_cli_login'
    if code in ('model_not_found', 'unsupported_model', 'model_not_supported'):
        return 'agent_cli_model'
    if code in ('invalid_configuration', 'invalid_config'):
        return 'agent_cli_configuration'
    message = error.get('message') if isinstance(error, dict) else error
    if not isinstance(message, str):
        return None
    text = message[:8192].lower()
    if re.search(r'(?m)^\s*(?:error:\s*)?(?:(?:error|failed) (?:loading|parsing|to load|to parse) '
                 r'(?:codex )?config(?:\.toml|uration)?|invalid (?:codex )?config(?:\.toml|uration)?)\b', text):
        return 'agent_cli_configuration'
    if re.search(r'\b(?:unexpected status 401 unauthorized|incorrect api key provided|not logged in'
                 r'|your access token could not be refreshed|please log out and sign in again)\b', text):
        return 'agent_cli_login'
    if re.search(r"""\b(?:model(?: ['"`][^'"`\n]{1,200}['"`])? (?:does not exist|is not supported|was not found)"""
                 r"|you do not have access to (?:the )?model)\b", text):
        return 'agent_cli_model'
    return None


def failure(error: object, fallback: str = 'agent_cli_turn_failed') -> ProjectError:
    code = classify(error) or fallback
    messages = {
        'agent_cli_login': 'Codex 未登录或凭据被拒绝。请在终端运行 codex login status，检查登录状态或 API 凭据。',
        'agent_cli_model': 'Codex 无法使用当前模型。请在对话输入框的 Agent 菜单中选择其他模型。',
        'agent_cli_configuration': 'Codex 无法加载配置。请在终端运行 codex login status，按提示检查本机配置。',
        'agent_cli_turn_failed': 'Codex 未能完成本轮对话。请查看本轮轨迹了解失败详情。',
        'agent_cli_exit': 'Codex 在完成本轮对话前退出。请查看本轮轨迹。',
        'agent_cli_output_invalid': 'Codex 未返回可识别的输出。请查看本轮轨迹。',
    }
    return ProjectError(messages[code], 401 if code == 'agent_cli_login' else 502, code=code)


def _trace_detail(error: object) -> str:
    message = error.get('message') if isinstance(error, dict) else error
    text = message[:8192].lower() if isinstance(message, str) else ''
    clues = [classify(error)]
    if status := re.search(r'\b(?:unexpected status|http) ([45]\d\d)\b', text):
        clues.append('HTTP ' + status[1])
    if location := re.search(r'\bconfig\.toml:\d{1,7}:\d{1,7}\b', text):
        clues.append(location[0])
    for reason in ('reconnecting', 'connection failed', 'connection refused', 'timed out',
                   'rate limit', 'stream disconnected', 'context window', 'quota exceeded',
                   'permission denied', 'out of memory', 'model metadata', 'fallback metadata'):
        if reason in text:
            clues.append(reason)
    return ' '.join(filter(None, clues)) or '[redacted]'


def trace_event(event: dict) -> dict:
    raw = event.get('native', {})
    kind = raw.get('type')
    if kind == 'turn.failed':
        return {'native': {'type': kind, 'error': {'message': _trace_detail(raw.get('error'))}}}
    if kind == 'error':
        return {'native': {'type': kind, 'message': _trace_detail(raw)}}
    if kind == 'diagnostic':
        return {'native': {key: _trace_detail(value) if key in ('stdout', 'stderr') and value else value
                           for key, value in raw.items()}}
    item = raw.get('item')
    if isinstance(item, dict) and item.get('type') == 'error':
        safe = {'type': 'error', 'message': _trace_detail(item)}
        if isinstance(item.get('id'), str) and re.fullmatch(r'item_\d{1,20}', item['id']):
            safe['id'] = item['id']
        return {'native': {'type': kind, 'item': safe}}
    return event

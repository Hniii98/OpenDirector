"""Names and MIME extensions for media files; existing asset records remain unchanged."""

MIME_EXTENSIONS: dict[str, str] = {
    'font/otf': 'otf',
    'font/ttf': 'ttf',
    'font/woff': 'woff',
    'font/woff2': 'woff2',
    'text/plain': 'txt',
    'text/markdown': 'md',
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/gif': 'gif',
    'image/webp': 'webp',
    'image/heic': 'heic',
    'image/heif': 'heif',
    'video/mp4': 'mp4',
    'video/quicktime': 'mov',
    'video/webm': 'webm',
    'video/x-matroska': 'mkv',
    'audio/mp4': 'm4a',
    'audio/wav': 'wav',
    'audio/mpeg': 'mp3',
    'audio/flac': 'flac',
    'audio/ogg': 'ogg',
    'audio/webm': 'webm',
}


def extension_for_mime(mime_type: str, default: str = '') -> str:
    ext = MIME_EXTENSIONS.get((mime_type or '').split(';')[0].strip().lower())
    return ext if ext is not None else default


def with_extension(name: str, suffix: str) -> str:
    extension = '.' + suffix.lstrip('.')
    while name.lower().endswith(extension.lower()):
        name = name[:-len(extension)]
    return (name or '素材') + extension

"""Render verified chat documents as editable Markdown."""
import re

from opendirector.domain.creation.contract_messages import contract_text
from opendirector.domain.projects import ProjectError
from opendirector.media.docx import DocxProjection


MAX_TABLE_CELLS = 12_000


def _incomplete():
    raise ProjectError(contract_text('document_incomplete'), 422, code='document_incomplete')


def _literal(value):
    return re.sub(r'[\\\x60*_~\[\]<>|&#!$]', lambda m: '\\' + m[0], str(value))


def _table(rows):
    width = max(map(len, rows), default=0)
    if not width or width * len(rows) > MAX_TABLE_CELLS:
        _incomplete()
    lines = []
    for row in rows:
        fields = [_literal(cell).replace('\r\n', '\n').replace('\r', '\n').replace('\n', '<br>') for cell in row]
        lines.append('| ' + ' | '.join(fields + [''] * (width - len(row))) + ' |')
    lines.insert(1, '|' + '---|' * width)
    return '\n'.join(lines)


def _sheet(sheet):
    rows, columns = {}, set()
    for address, value in sheet['cells'].items():
        column, number = re.fullmatch(r'([A-Z]+)(\d+)', address).groups()
        if isinstance(value, dict):
            value = value['cached']
            if value is None:
                _incomplete()
        columns.add(column)
        rows.setdefault(int(number), {})[column] = value
    keys = sorted(columns, key=lambda c: (len(c), c))
    if (len(keys) + 1) * (len(rows) + 1) > MAX_TABLE_CELLS:
        _incomplete()
    title = '## ' + _literal(sheet['name'])
    if not rows:
        return title
    data = [[n, *(row.get(key, '') for key in keys)] for n, row in sorted(rows.items())]
    return title + '\n\n' + _table([['', *keys], *data])


def spreadsheet_text(data):
    if 'records' in data:
        return _table([record['fields'] for record in data['records']])
    return '\n\n'.join(_sheet(sheet) for sheet in data['sheets'] if not sheet.get('hidden'))


def docx_text(document: DocxProjection):
    if document.content['skippedTables']:
        _incomplete()
    blocks = []
    for paragraph in document.paragraphs:
        lines = (re.sub(r'^(\s*\d*)([-+=.)])', r'\1\\\2', _literal(line)) for line in paragraph.split('\n'))
        blocks.append('\n\n'.join(lines))
    for table in reversed(document.content.get('tables', [])):
        blocks.insert(table['afterParagraph'], _table(table['rows']))
    return '\n\n'.join(blocks)

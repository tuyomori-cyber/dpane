"""Read-only, key-level MIME restoration experiment; never writes settings.

This only plans the [Default Applications] inode/directory line. Association
lists, effective defaults, other precedence files and concurrent writers must
be resolved before any such plan can safely be applied.
"""
from dataclasses import dataclass


class MimePlanError(ValueError):
    pass


@dataclass(frozen=True)
class Plan:
    status: str
    content: bytes | None
    prior_file_absent: bool


def _locate(data):
    if data is None:
        return [], None
    if (not isinstance(data, bytes) or b'\0' in data
            or b'\r' in data.replace(b'\r\n', b'')):
        raise MimePlanError('設定ファイルが不正です')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise MimePlanError('UTF-8として読めません') from error
    parts = text.split('\n')
    lines = [part + '\n' for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    section = None
    seen = False
    index = None
    for number, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith(('#', ';')):
            continue
        if stripped.startswith('['):
            if not stripped.endswith(']') or stripped.count('[') != 1 or stripped.count(']') != 1:
                raise MimePlanError('セクション形式が不正です')
            section = stripped[1:-1]
            if section == 'Default Applications':
                if seen:
                    raise MimePlanError('既定設定のセクションが重複しています')
                seen = True
            continue
        if '=' not in line or section is None:
            raise MimePlanError('設定行を安全に解釈できません')
        key = line.split('=', 1)[0].strip()
        if section == 'Default Applications' and key == 'inode/directory':
            if index is not None:
                raise MimePlanError('フォルダの既定設定が重複しています')
            index = number
    return lines, index


def plan(before, applied, current):
    """Compare exact target lines; preserve any later change to that line."""
    old_lines, old_index = _locate(before)
    applied_lines, applied_index = _locate(applied)
    current_lines, current_index = _locate(current)
    if applied_index is None:
        raise MimePlanError('変更後のフォルダ既定設定がありません')
    applied_line = applied_lines[applied_index].rstrip('\r\n')
    current_line = None if current_index is None else current_lines[current_index].rstrip('\r\n')
    if current_line != applied_line:
        return Plan('changed-by-others', current, before is None)
    if old_index is None:
        del current_lines[current_index]
    else:
        ending = '\r\n' if current_lines[current_index].endswith('\r\n') else (
            '\n' if current_lines[current_index].endswith('\n') else '')
        current_lines[current_index] = old_lines[old_index].rstrip('\r\n') + ending
    return Plan('restore-target', ''.join(current_lines).encode('utf-8'), before is None)

"""Read-only, key-level MIME restoration experiment; never writes settings.

These plans do not apply changes. Effective defaults, other precedence files,
and concurrent writers must be resolved before a plan can safely be applied.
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


_SECTIONS = ('Default Applications', 'Added Associations', 'Removed Associations')


def _locate_all(data):
    if data is None:
        return [], {}, {}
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
    sections, targets = {}, {}
    section = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith(('#', ';')):
            continue
        if stripped.startswith('['):
            if not stripped.endswith(']') or stripped.count('[') != 1 or stripped.count(']') != 1:
                raise MimePlanError('セクション形式が不正です')
            section = stripped[1:-1]
            if section in _SECTIONS:
                if section in sections:
                    raise MimePlanError('対象のセクションが重複しています')
                sections[section] = index
            continue
        if '=' not in line or section is None:
            raise MimePlanError('設定行を安全に解釈できません')
        if section in _SECTIONS and line.split('=', 1)[0].strip() == 'inode/directory':
            if section in targets:
                raise MimePlanError('対象の設定が重複しています')
            targets[section] = index
    return lines, sections, targets


def plan_associations(before, applied, current):
    """Plan all three target keys together, preserving other keys and conflicts.

    This deliberately stops the entire plan if any target differs from the
    recorded applied state; the caller must also check effective associations.
    """
    old_lines, _, old_targets = _locate_all(before)
    applied_lines, _, applied_targets = _locate_all(applied)
    current_lines, _, current_targets = _locate_all(current)

    def target(lines, indexes, section):
        index = indexes.get(section)
        return None if index is None else lines[index].rstrip('\r\n')

    if any(target(current_lines, current_targets, section)
           != target(applied_lines, applied_targets, section) for section in _SECTIONS):
        return Plan('changed-by-others', current, before is None)
    if all(target(old_lines, old_targets, section)
           == target(applied_lines, applied_targets, section) for section in _SECTIONS):
        return Plan('unchanged', current, before is None)

    newline = '\r\n' if current is not None and b'\r\n' in current else '\n'
    for section in _SECTIONS:
        _, sections, targets = _locate_all(''.join(current_lines).encode('utf-8'))
        old_line = target(old_lines, old_targets, section)
        index = targets.get(section)
        if index is not None and old_line is None:
            del current_lines[index]
        elif index is not None:
            ending = '\r\n' if current_lines[index].endswith('\r\n') else (
                '\n' if current_lines[index].endswith('\n') else '')
            current_lines[index] = old_line + ending
        elif old_line is not None:
            if section in sections:
                position = sections[section] + 1
                if not current_lines[position - 1].endswith('\n'):
                    current_lines[position - 1] += newline
                current_lines.insert(position, old_line + newline)
            else:
                if current_lines and not current_lines[-1].endswith('\n'):
                    current_lines[-1] += newline
                current_lines.extend((f'[{section}]{newline}', old_line + newline))
    return Plan('restore-target', ''.join(current_lines).encode('utf-8'), before is None)

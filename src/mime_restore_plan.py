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


def _plan_candidate_change(before, desktop_id, *, change_default):
    """Build an association or explicit-default proposal without I/O."""
    if (not isinstance(desktop_id, str) or not desktop_id.endswith('.desktop')
            or any(c in desktop_id for c in ';\r\n\0/\\') or desktop_id.strip() != desktop_id):
        raise MimePlanError('desktop IDが不正です')
    if isinstance(before, bytes) and before and not before.endswith(b'\n'):
        raise MimePlanError('終端のない設定行を安全に変更できません')
    lines, sections, targets = _locate_all(before)
    removed_index = targets.get('Removed Associations')
    if removed_index is not None:
        value = lines[removed_index].split('=', 1)[1].strip()
        if value and not value.endswith(';'):
            raise MimePlanError('除外アプリ一覧の形式が不正です')
        removed = value.split(';')[:-1] if value else []
        if any(not item or item.strip() != item for item in removed) or len(removed) != len(set(removed)):
            raise MimePlanError('除外アプリ一覧を安全に解釈できません')
        if desktop_id in removed:
            ending = ('\r\n' if lines[removed_index].endswith('\r\n') else
                      ('\n' if lines[removed_index].endswith('\n') else ''))
            remaining = [item for item in removed if item != desktop_id]
            lines[removed_index] = 'inode/directory=' + ''.join(item + ';' for item in remaining) + ending
    newline = '\r\n' if before and b'\r\n' in before else '\n'
    if change_default:
        index = targets.get('Default Applications')
        prior = []
        if index is not None:
            value = lines[index].split('=', 1)[1].strip()
            if value and not value.endswith(';') and (';' in value or not value.endswith('.desktop')):
                raise MimePlanError('既定アプリ一覧の形式が不正です')
            prior = (value.split(';')[:-1] if value.endswith(';') else [value]) if value else []
            if any(not item or item.strip() != item for item in prior) or len(prior) != len(set(prior)):
                raise MimePlanError('既定アプリ一覧を安全に解釈できません')
        proposed = 'inode/directory=' + ';'.join([desktop_id] + [x for x in prior if x != desktop_id]) + ';'
        if index is not None:
            ending = '\r\n' if lines[index].endswith('\r\n') else ('\n' if lines[index].endswith('\n') else '')
            lines[index] = proposed + ending
        elif 'Default Applications' in sections:
            position = sections['Default Applications'] + 1
            if not lines[position - 1].endswith('\n'):
                lines[position - 1] += newline
            lines.insert(position, proposed + newline)
        else:
            if lines and not lines[-1].endswith('\n'):
                lines[-1] += newline
            lines.extend(('[Default Applications]' + newline, proposed + newline))
    lines, sections, targets = _locate_all(''.join(lines).encode('utf-8'))
    index = targets.get('Added Associations')
    if index is not None:
        value = lines[index].split('=', 1)[1].strip()
        if value and not value.endswith(';'):
            raise MimePlanError('追加アプリ一覧の形式が不正です')
        added = value.split(';')[:-1] if value else []
        if any(not item or item.strip() != item for item in added) or len(added) != len(set(added)):
            raise MimePlanError('追加アプリ一覧を安全に解釈できません')
        ending = '\r\n' if lines[index].endswith('\r\n') else ('\n' if lines[index].endswith('\n') else '')
        lines[index] = ('inode/directory=' + ''.join(item + ';' for item in
                        [desktop_id] + [x for x in added if x != desktop_id]) + ending)
    elif 'Added Associations' in sections:
        position = sections['Added Associations'] + 1
        if not lines[position - 1].endswith('\n'):
            lines[position - 1] += newline
        lines.insert(position, 'inode/directory=' + desktop_id + ';' + newline)
    else:
        if lines and not lines[-1].endswith('\n'):
            lines[-1] += newline
        lines.extend(('[Added Associations]' + newline, 'inode/directory=' + desktop_id + ';' + newline))
    return ''.join(lines).encode('utf-8')


def plan_default_change(before, desktop_id):
    """Plan an explicit default change and its association."""
    return _plan_candidate_change(before, desktop_id, change_default=True)


def plan_candidate_association(before, desktop_id):
    """Plan the candidate association without changing the default line."""
    return _plan_candidate_change(before, desktop_id, change_default=False)


def plan_default_guard(before, effective_id):
    """Plan a protective explicit default for a missing user default, without I/O.

    The caller must separately establish the effective ID and precedence, and
    journal the original and planned bytes before applying this proposal.
    """
    if (not isinstance(effective_id, str) or not effective_id.endswith('.desktop')
            or not effective_id or effective_id.strip() != effective_id
            or any(c in effective_id for c in ';\r\n\0/\\')):
        raise MimePlanError('実効既定のdesktop IDが不正です')
    if isinstance(before, bytes) and before and not before.endswith(b'\n'):
        raise MimePlanError('終端のない設定行を安全に変更できません')
    lines, sections, targets = _locate_all(before)
    if 'Default Applications' in targets:
        raise MimePlanError('既存のフォルダ既定を保護設定で置き換えられません')
    newline = '\r\n' if before and b'\r\n' in before else '\n'
    entry = f'inode/directory={effective_id};{newline}'
    if 'Default Applications' in sections:
        lines.insert(sections['Default Applications'] + 1, entry)
    else:
        lines.extend(('[Default Applications]' + newline, entry))
    return ''.join(lines).encode('utf-8')


def plan_guard_restore(before, effective_id, current):
    """Plan removal of an unchanged guard while preserving unrelated lines.

    This is a text plan only. The caller must establish file ownership,
    identity, durable journal state and candidate removal before applying it.
    """
    guarded = plan_default_guard(before, effective_id)
    _, old_sections, _ = _locate_all(before)
    expected_lines, _, expected_targets = _locate_all(guarded)
    lines, sections, targets = _locate_all(current)
    index = targets.get('Default Applications')
    expected_index = expected_targets['Default Applications']
    if (index is None or lines[index].rstrip('\r\n') !=
            expected_lines[expected_index].rstrip('\r\n')):
        return Plan('changed-by-others', current, before is None)
    del lines[index]
    if 'Default Applications' not in old_sections:
        section_index = sections['Default Applications']
        next_index = next((i for i in range(section_index + 1, len(lines))
                           if lines[i].strip().startswith('[')), len(lines))
        if next_index == section_index + 1:
            del lines[section_index]
    result = ''.join(lines).encode('utf-8')
    return Plan('restore-target', None if before is None and not result else result, before is None)


def candidate_default_preflight(config, effective_id, candidate_id, *, higher_priority_absent):
    """Narrow prerequisite, not authority to register a candidate.

    The caller must independently establish the effective value, check every
    higher-priority desktop-specific source, and keep the observations current
    through registration. Unknown or ambiguous observations refuse.
    """
    if (higher_priority_absent is not True or not isinstance(effective_id, str)
            or not isinstance(candidate_id, str) or not candidate_id.endswith('.desktop')
            or any(c in candidate_id for c in ';\r\n\0/\\')):
        return False
    if (not effective_id.endswith('.desktop') or effective_id == candidate_id
            or any(c in effective_id for c in ';\r\n\0/\\')):
        return False
    lines, _, targets = _locate_all(config)
    index = targets.get('Default Applications')
    if index is None:
        return False
    value = lines[index].split('=', 1)[1].strip()
    if not value.endswith(';') and (';' in value or not value.endswith('.desktop')):
        return False
    ids = value.split(';')[:-1] if value.endswith(';') else [value]
    if not ids or any(not item or item.strip() != item for item in ids) or len(ids) != len(set(ids)):
        return False
    return ids[0] == effective_id


def plan_associations(before, applied, current):
    """Plan changed target keys together, preserving other keys and conflicts.

    This stops if a key changed by the operation differs from its applied
    state. A caller must separately assess unchanged keys, effective defaults,
    file identity and concurrent writers before applying the plan.
    """
    old_lines, _, old_targets = _locate_all(before)
    applied_lines, _, applied_targets = _locate_all(applied)
    current_lines, _, current_targets = _locate_all(current)

    def target(lines, indexes, section):
        index = indexes.get(section)
        return None if index is None else lines[index].rstrip('\r\n')

    changed = tuple(section for section in _SECTIONS
                    if target(old_lines, old_targets, section)
                    != target(applied_lines, applied_targets, section))
    if any(target(current_lines, current_targets, section)
           != target(applied_lines, applied_targets, section) for section in changed):
        return Plan('changed-by-others', current, before is None)
    if not changed:
        return Plan('unchanged', current, before is None)

    newline = '\r\n' if current is not None and b'\r\n' in current else '\n'
    for section in changed:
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


def plan_candidate_restoration(before, applied, current, desktop_id):
    """Plan a candidate-only restoration after authenticating its intended delta.

    This is not authority to modify a file. In particular, callers must
    independently validate the journal, target identity, precedence, current
    effective default, candidate and concurrent changes.
    """
    expected = plan_candidate_association(before, desktop_id)
    if applied != expected or applied == before:
        raise MimePlanError('候補の関連付け記録が一致しません')
    proposal = plan_associations(before, applied, current)
    if proposal.status != 'restore-target' or proposal.content is None:
        return proposal
    _, before_sections, _ = _locate_all(before)
    _, applied_sections, _ = _locate_all(applied)
    lines, _, _ = _locate_all(proposal.content)
    # Candidate registration may have introduced a section as well as its
    # target key. Remove only that section's now-empty header; later comments
    # and unrelated entries belong to the current configuration.
    for section in set(applied_sections) - set(before_sections):
        _, sections, _ = _locate_all(''.join(lines).encode('utf-8'))
        if section not in sections:
            continue
        index = sections[section]
        end = next((i for i in range(index + 1, len(lines)) if lines[i].strip().startswith('[')), len(lines))
        if end == index + 1:
            del lines[index]
    result = ''.join(lines).encode('utf-8')
    return Plan(proposal.status, None if proposal.prior_file_absent and not result else result,
                proposal.prior_file_absent)


def _directory_targets(data):
    lines, _, targets = _locate_all(data)
    return {section: (None if section not in targets else lines[targets[section]].rstrip('\r\n'))
            for section in _SECTIONS}


def plan_guarded_default_change(associated, current, desktop_id):
    """Plan selecting a guarded candidate while preserving unrelated changes.

    The caller must authenticate the association, target identity, environment,
    candidate and GIO state. This function does not authorize a write.
    """
    if not isinstance(associated, bytes) or not isinstance(current, bytes):
        raise MimePlanError('候補付きの設定がありません')
    if _directory_targets(associated) != _directory_targets(current):
        return Plan('changed-by-others', current, False)
    return Plan('change-target', plan_default_change(current, desktop_id), False)


def plan_guarded_default_restore(before, applied, current, desktop_id):
    """Plan undoing a guarded default while preserving unrelated changes."""
    if not all(isinstance(item, bytes) for item in (before, applied, current)):
        raise MimePlanError('既定変更の設定がありません')
    if applied != plan_default_change(before, desktop_id):
        raise MimePlanError('既定変更の予定が一致しません')
    applied_targets, current_targets = _directory_targets(applied), _directory_targets(current)
    if any(applied_targets[section] != current_targets[section] for section in _SECTIONS):
        return Plan('changed-by-others', current, False)
    result = plan_associations(before, applied, current)
    if result.status != 'restore-target' or result.content is None:
        return result
    _, previous_sections, _ = _locate_all(before)
    lines, sections, _ = _locate_all(result.content)
    if 'Default Applications' not in previous_sections and 'Default Applications' in sections:
        index = sections['Default Applications']
        end = next((i for i in range(index + 1, len(lines)) if lines[i].strip().startswith('[')), len(lines))
        if end == index + 1:
            del lines[index]
    return Plan(result.status, ''.join(lines).encode('utf-8'), result.prior_file_absent)

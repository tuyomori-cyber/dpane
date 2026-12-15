#!/usr/bin/python3 -I
"""Independent, read-only diagnostic candidate; recovery is not implemented."""
import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import installation_foundation as foundation
import installation_registry as registry


def inspect():
    """Attempt a locked snapshot, then report a non-authoritative fallback."""
    try:
        handle = registry.acquire(shared=True)
    except (registry.RegistryError, foundation.FoundationError, OSError) as error:
        result = {'lock': 'unavailable', 'lock_error': str(error), 'authorizes_recovery': False}
        return _snapshots(result)
    with handle:
        result = {'lock': 'shared', 'authorizes_recovery': False}
        return _snapshots(result)


def _snapshots(result):
    for name, operation in (('foundation', foundation.inspect), ('registry', registry.inspect)):
        try:
            result[name] = operation()
        except (registry.RegistryError, foundation.FoundationError, OSError) as error:
            result[name] = {'status': 'unavailable', 'error': str(error)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('inspect',))
    parser.parse_args()
    print(json.dumps(inspect(), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())

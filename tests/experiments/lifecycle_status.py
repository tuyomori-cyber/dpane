#!/usr/bin/python3
"""Read-only diagnostic for the isolated lifecycle prototype, not an installer."""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import lifecycle_transaction as transaction


def main():
    parser = argparse.ArgumentParser(description="隔離試作のロック初期化記録を非破壊で点検")
    parser.add_argument("directory", help="試験用ロックディレクトリの絶対パス")
    args = parser.parse_args()
    try:
        result = transaction.inspect(args.directory)
    except transaction.TransactionError as error:
        print(f"点検できません: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

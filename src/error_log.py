"""Bounded, local error history with persistent acknowledgement state."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import uuid

MAX_LOG_BYTES = 10 * 1024


class ErrorLog:
    """Keep pending changes in memory when the backing file cannot be saved."""

    def __init__(self, path: Path):
        self.path = path
        self.records: list[dict] = []
        self.discarded = 0
        self.save_error: str | None = None
        self.load_error: str | None = None
        try:
            raw = path.read_bytes()
            if len(raw) > MAX_LOG_BYTES:
                raise ValueError("ログがサイズ上限を超えています")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("ログの形式が不正です")
            records = data.get("records")
            discarded = data.get("discarded")
            if not isinstance(records, list) or type(discarded) is not int or discarded < 0:
                raise ValueError("ログの内容が不正です")
            for record in records:
                if (not isinstance(record, dict)
                    or any(not isinstance(record.get(key), str) for key in ("id", "kind", "target", "message", "first", "last"))
                    or type(record.get("count")) is not int or record["count"] < 1
                    or type(record.get("confirmed")) is not bool):
                    raise ValueError("ログの記録が不正です")
            if len({record["id"] for record in records}) != len(records):
                raise ValueError("ログの識別子が重複しています")
            self.records = records
            self.discarded = discarded
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError, ValueError, TypeError) as error:
            # Preserve an unreadable or malformed file; never replace it automatically.
            self.load_error = str(error)
            self.save_error = f"既存ログを読み込めません: {error}"

    @property
    def unconfirmed(self) -> int:
        return sum(not record["confirmed"] for record in self.records)

    def snapshot(self) -> dict:
        return {"records": [record.copy() for record in self.records], "unconfirmed": self.unconfirmed,
                "discarded": self.discarded, "saveError": self.save_error, "loadError": self.load_error}

    def _encoded(self) -> bytes:
        document = {"version": 1, "discarded": self.discarded, "records": self.records}
        return (json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    def _fit(self) -> None:
        while len(self._encoded()) > MAX_LOG_BYTES and len(self.records) > 1:
            self.records.pop(0)
            self.discarded += 1
        # Preserve a usable prefix even for an exceptionally large single error.
        if self.records and len(self._encoded()) > MAX_LOG_BYTES:
            record = self.records[-1]
            record["truncated"] = True
            for field in ("message", "target", "kind", "first", "last"):
                while len(self._encoded()) > MAX_LOG_BYTES and record[field]:
                    record[field] = record[field][:len(record[field]) // 2]
        if len(self._encoded()) > MAX_LOG_BYTES:
            raise ValueError("エラーログのサイズを制限できません")

    def record(self, kind: str, target: str, message: str, *, timestamp: str | None = None) -> None:
        timestamp = timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds")
        if not all(isinstance(value, str) for value in (kind, target, message, timestamp)):
            raise TypeError("エラーの内容は文字列で指定してください")
        last = self.records[-1] if self.records else None
        if last and not last.get("truncated") and (last["kind"], last["target"], last["message"]) == (kind, target, message):
            last["last"] = timestamp
            last["count"] += 1
            last["confirmed"] = False
        else:
            self.records.append({"id": uuid.uuid4().hex, "kind": kind, "target": target, "message": message,
                                 "first": timestamp, "last": timestamp, "count": 1, "confirmed": False})
        self._fit()
        self.save()

    def confirm(self, record_id: str) -> bool:
        record = next((record for record in self.records if record["id"] == record_id), None)
        if record is None:
            return False
        record["confirmed"] = True
        self.save()
        return True

    def save(self) -> bool:
        if self.load_error:
            return False
        temporary = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, prefix=".error-log-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(self._encoded())
            os.replace(temporary, self.path)
            self.save_error = None
            return True
        except OSError as error:
            self.save_error = str(error)
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

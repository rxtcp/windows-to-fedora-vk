#!/usr/bin/env bash
set -euo pipefail

exec python3 - "${BASH_SOURCE[0]}" "$@" <<'PY'
import argparse
import base64
import binascii
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
import zlib


class PartError(ValueError):
    def __init__(self, number, message):
        super().__init__(message)
        self.number = number


def parse_header(text, name):
    try:
        header = json.loads(text)
    except ValueError as error:
        raise ValueError(f"{name}: повреждён заголовок JSON.") from error
    if not isinstance(header, dict):
        raise ValueError(f"{name}: ожидается заголовок JSON.")
    return header


def read_part(path, number, manifest, expected_size):
    header_text, _, payload = path.read_text(encoding="utf-8-sig").partition("\n")
    header = parse_header(header_text, path.name)
    if header.get("transfer_id") != manifest["transfer_id"]:
        raise ValueError(f"{path.name}: часть из другой пересылки.")
    if header.get("part") != number or header.get("part_count") != manifest["part_count"]:
        raise ValueError(f"{path.name}: номер или количество частей в заголовке не совпадает.")

    try:
        data = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError(f"{path.name}: повреждён текст Base64.") from error
    if len(data) != expected_size:
        raise ValueError(f"{path.name}: ожидалось {expected_size} байт, получено {len(data)}.")
    if hashlib.sha256(data).hexdigest() != header.get("sha256"):
        raise ValueError(f"{path.name}: SHA-256 части не совпадает.")
    return data


def rebuild_archive(inbox, archive):
    manifest_path = inbox / "00-manifest.txt"
    if not manifest_path.is_file():
        raise ValueError(f"Сохраните диагностический файл: {manifest_path}")
    manifest = parse_header(manifest_path.read_text(encoding="utf-8-sig"), manifest_path.name)
    if (manifest.get("version"), manifest.get("archive"), manifest.get("encoding")) != (1, "ZIP", "Base64"):
        raise ValueError("00-manifest.txt: неподдерживаемый формат пересылки.")
    for field in ("archive_bytes", "chunk_bytes", "part_count"):
        value = manifest.get(field)
        if type(value) is not int or value < 1:
            raise ValueError(f"00-manifest.txt: неверное значение {field}.")
    for field, pattern in (("transfer_id", r"[0-9a-f]{32}"), ("archive_sha256", r"[0-9a-f]{64}")):
        value = manifest.get(field)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"00-manifest.txt: неверное значение {field}.")

    remaining = manifest["archive_bytes"]
    chunk_size = manifest["chunk_bytes"]
    part_count = manifest["part_count"]
    if (remaining + chunk_size - 1) // chunk_size != part_count:
        raise ValueError("00-manifest.txt: размеры и количество частей не согласуются.")

    filenames = {path.name for path in inbox.glob("part-*.txt")}
    archive_hash = hashlib.sha256()
    with archive.open("wb") as target:
        for number in range(1, part_count + 1):
            filename = f"part-{number:06d}.txt"
            if filename not in filenames:
                raise PartError(number, f"Отсутствует часть {filename}.")
            try:
                data = read_part(inbox / filename, number, manifest, min(chunk_size, remaining))
            except ValueError as error:
                raise PartError(number, str(error)) from error
            target.write(data)
            archive_hash.update(data)
            remaining -= len(data)
            filenames.remove(filename)

    if filenames:
        raise ValueError(f"Лишний файл с частью: {min(filenames)}.")
    if archive_hash.hexdigest() != manifest["archive_sha256"]:
        raise ValueError("SHA-256 восстановленного ZIP не совпадает с диагностическим файлом.")


def extract_archive(archive, staging):
    with zipfile.ZipFile(archive) as source:
        for entry in source.infolist():
            name = entry.orig_filename
            is_directory = name.endswith("/")
            components = name.removesuffix("/").split("/")
            if any(part in ("", ".", "..") or re.search(r"[\\:\x00]", part) for part in components):
                raise ValueError(f"Недопустимый путь в ZIP: {name!r}.")
            entry_type = stat.S_IFMT(entry.external_attr >> 16)
            if entry_type not in (0, stat.S_IFDIR if is_directory else stat.S_IFREG):
                raise ValueError(f"Неподдерживаемый тип записи в ZIP: {name!r}.")

            output = staging.joinpath(*components)
            if is_directory:
                output.mkdir(parents=True, exist_ok=True)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with source.open(entry) as entry_data, output.open("xb") as target:
                    shutil.copyfileobj(entry_data, target)


def publish(staging, destination):
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise ValueError(f"Ожидается обычная папка: {destination}")
    if destination.exists():
        result = subprocess.run(
            ["mv", "--exchange", "--no-copy", "-T", "--", staging, destination],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise ValueError(f"Не удалось заменить {destination}: {result.stderr.strip()}")
    else:
        staging.rename(destination)


def publish_history(staging, history_dir):
    directory_fd = os.open(history_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        next_prefix = 1_000_000_000
        for entry in history_dir.iterdir():
            match = re.match(r"([0-9]{9})__", entry.name)
            if match:
                next_prefix = min(next_prefix, int(match[1]))
        if next_prefix == 0:
            raise ValueError(f"Исчерпаны номера папок в {history_dir}.")

        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        destination = history_dir / f"{next_prefix - 1:09d}__{timestamp}"
        staging.rename(destination)
        return destination
    finally:
        os.close(directory_fd)


def main():
    root = Path(sys.argv[1]).resolve().parent
    parser = argparse.ArgumentParser(prog="bash import.sh", description="Проверить и распаковать пересылку.")
    parser.add_argument("inbox", nargs="?", type=Path, default=root / "given_after_exports")
    parser.add_argument("--history-dir", type=Path, help="Папка для хранения отдельных импортов.")
    parser.add_argument("--report-bad-part", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(sys.argv[2:])

    work_root = args.history_dir if args.history_dir is not None else root
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".vk-import-", dir=work_root) as work:
        archive = Path(work) / "archive.zip"
        staging = Path(work) / "restored"
        staging.mkdir()
        try:
            rebuild_archive(args.inbox, archive)
        except PartError as error:
            if args.report_bad_part:
                print(f"VK_BAD_PART={error.number}", file=sys.stderr)
            raise
        extract_archive(archive, staging)
        if args.history_dir is not None:
            destination = publish_history(staging, args.history_dir)
        else:
            destination = root / "ready_to_use"
            publish(staging, destination)
    print(f"Готово. Проверенные файлы и папки находятся в {destination}")


try:
    main()
except (OSError, ValueError, zipfile.BadZipFile, zlib.error, RuntimeError) as error:
    print(f"Ошибка импорта: {error}", file=sys.stderr)
    sys.exit(1)
PY

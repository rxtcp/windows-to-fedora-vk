#!/usr/bin/env python3
import argparse
import getpass
import http.client
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen


MANIFEST = "00-manifest.txt"
PAGE_SIZE = 200


def read_env(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return None
    settings = {}
    for line in lines:
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not name or name.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        settings[name] = value
    return settings


def vk_call(method, token, **parameters):
    query = urlencode({"v": "5.199", **parameters})
    request = Request(f"https://api.vk.ru/method/{method}?{query}")
    request.add_unredirected_header("Authorization", f"Bearer {token}")

    for attempt in range(3):
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
        if "error" not in result:
            return result["response"]
        error = result["error"]
        if error.get("error_code") != 6 or attempt == 2:
            raise ValueError(f"VK API ({error.get('error_code')}): {error.get('error_msg')}")
        time.sleep(1)


def sender_id(sender, token):
    if re.fullmatch(r"[0-9]+", sender):
        peer_id = int(sender)
        if peer_id > 0:
            return peer_id
        raise ValueError("Числовой ID отправителя должен быть положительным.")

    account = vk_call("utils.resolveScreenName", token, screen_name=sender)
    if isinstance(account, dict) and account.get("type") == "user":
        peer_id = account.get("object_id")
        if type(peer_id) is int and peer_id > 0:
            return peer_id
    raise ValueError(f"VK не нашёл аккаунт пользователя по адресу {sender!r}. Проверьте VK_SENDER в .env.")


def incoming_texts(peer_id, token):
    offset = 0
    while True:
        page = vk_call("messages.getHistory", token, peer_id=peer_id, offset=offset, count=PAGE_SIZE, rev=0)
        messages = page["items"]
        for message in messages:
            if message.get("from_id") == peer_id and message.get("text"):
                yield message["text"]
        offset += len(messages)
        if not messages or offset >= page["count"]:
            return


def find_transfer_files(peer_id, token):
    # Join fragments without adding characters, including when a header was split.
    messages = list(incoming_texts(peer_id, token))
    transcript = "".join(text.removeprefix("\ufeff") for text in reversed(messages))
    decoder = json.JSONDecoder()
    transfers = {}
    files = {}
    start = transcript.find("{")
    while start != -1:
        try:
            header, end = decoder.raw_decode(transcript, start)
        except json.JSONDecodeError:
            start = transcript.find("{", start + 1)
            continue

        start = transcript.find("{", end)
        transfer_id = header.get("transfer_id")
        if not isinstance(transfer_id, str):
            continue

        header_text = json.dumps(header, separators=(",", ":"))
        if {"archive_bytes", "archive_sha256"} <= header.keys():
            name = MANIFEST
            text = header_text
        else:
            number = header.get("part")
            if type(number) is not int or number < 1 or "sha256" not in header:
                continue
            name = f"part-{number:06d}.txt"
            # Base64 cannot contain an opening brace. The next JSON header ends this part.
            payload = transcript[end:start if start != -1 else len(transcript)]
            text = header_text + "\n" + payload

        files = transfers.setdefault(transfer_id, {})
        files[name] = text
    return files


def main():
    parser = argparse.ArgumentParser(description="Восстановить пересылку из текстовых сообщений сообщества VK.")
    parser.add_argument("peer_id", nargs="?", type=int, help="Числовой ID отправителя для разового запуска.")
    args = parser.parse_args()
    if args.peer_id is not None and args.peer_id < 1:
        parser.error("peer_id должен быть положительным ID пользователя.")

    root = Path(__file__).resolve().parent
    settings = read_env(root / ".env")
    sender = (settings or {}).get("VK_SENDER")
    if args.peer_id is None and not sender:
        parser.error("Укажите короткий адрес или числовой ID отправителя в поле VK_SENDER файла .env.")

    if settings is None:
        token = getpass.getpass("Ключ сообщества VK: ").strip()
    else:
        token = settings.get("VK_COMMUNITY_TOKEN")
    if not token:
        parser.error("Укажите ключ сообщества VK в поле VK_COMMUNITY_TOKEN файла .env.")
    if not token.isascii() or any(character.isspace() for character in token):
        parser.error("Ключ сообщества VK должен быть одной строкой без пробелов.")

    peer_id = args.peer_id if args.peer_id is not None else sender_id(sender, token)
    files = find_transfer_files(peer_id, token)
    if MANIFEST not in files:
        raise ValueError(f"В диалоге {peer_id} не найдено сообщение с содержимым {MANIFEST}.")

    with tempfile.TemporaryDirectory(prefix="vk-receive-") as work:
        inbox = Path(work)
        for name, text in files.items():
            (inbox / name).write_text(text, encoding="utf-8")
        print(f"Собрано файлов пересылки: {len(files)}. Проверяю и распаковываю.", flush=True)
        history_dir = Path.home() / "Documents" / "given_from_windows"
        return subprocess.run(["bash", root / "import.sh", inbox, "--history-dir", history_dir]).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, http.client.HTTPException, ValueError, KeyError) as error:
        print(f"Ошибка получения пересылки: {error}", file=sys.stderr)
        sys.exit(1)

#!/usr/bin/env python3
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import getpass
import http.client
from itertools import accumulate
import json
from pathlib import Path
import re
import subprocess
import sys
import syslog
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import zlib

from vk_transfer_control import MAX_ROUNDS, WAIT_SECONDS, parse_control


MANIFEST = "00-manifest.txt"
PAGE_SIZE = 200
POLL_SECONDS = 3
IDLE_SECONDS = 45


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


def vk_call(method, token, *, post=False, **parameters):
    query = urlencode({"v": "5.199", **parameters})
    url = f"https://api.vk.ru/method/{method}"
    request = Request(url, data=query.encode("ascii")) if post else Request(f"{url}?{query}")
    request.add_unredirected_header("Authorization", f"Bearer {token}")

    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
                if error.code not in (408, 429, 500, 502, 503, 504):
                    raise OSError(f"{method}: {error}") from error
            if attempt == 2:
                raise OSError(f"{method}: {error}") from error
        else:
            if "error" not in result:
                return result["response"]
            error = result["error"]
            if error.get("error_code") != 6 or attempt == 2:
                raise ValueError(f"{method}: VK API ({error.get('error_code')}): {error.get('error_msg')}")
        time.sleep(attempt + 1)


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


def read_history(peer_id, token):
    offset = 0
    history = []
    while True:
        page = vk_call("messages.getHistory", token, peer_id=peer_id, offset=offset, count=PAGE_SIZE, rev=0)
        messages = page["items"]
        history.extend(messages)
        offset += len(messages)
        if not messages or offset >= page["count"]:
            return list(reversed(history))


def find_transfer_files(messages, transfer_id=None):
    # Join fragments without adding characters, including when a header was split.
    texts = [message["text"].removeprefix("\ufeff") for message in messages]
    lengths = [len(text) for text in texts]
    transcript = "".join(texts)
    decoder = json.JSONDecoder()
    transfers = {}
    latest_transfer = None
    start = transcript.find("{")
    while start != -1:
        header_start = start
        try:
            header, end = decoder.raw_decode(transcript, start)
        except json.JSONDecodeError:
            start = transcript.find("{", start + 1)
            continue

        start = transcript.find("{", end)
        if not isinstance(header, dict):
            continue
        header_id = header.get("transfer_id")
        if not isinstance(header_id, str) or (transfer_id is not None and header_id != transfer_id):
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
            payload_end = start if start != -1 else len(transcript)
            text = header_text + "\n" + transcript[end:payload_end]

        files, spans, _ = transfers.setdefault(header_id, ({}, {}, header_start))
        latest_transfer = header_id
        files[name] = text
        if name != MANIFEST:
            spans.setdefault(name, []).append((end, payload_end))
    files, spans, transfer_start = transfers.get(latest_transfer, ({}, {}, 0))
    first_message = bisect_right([0, *accumulate(lengths)], transfer_start) - 1
    return files, spans, lengths, first_message


def expand_messages(peer_id, token, messages):
    updated = set()
    methods = (
        ("messages.getById", "id", "message_ids", {"preview_length": 0}),
        ("messages.getByConversationMessageId", "conversation_message_id",
         "conversation_message_ids", {"peer_id": peer_id}),
    )
    for method, id_key, argument, options in methods:
        by_id = {
            message[id_key]: (index, message)
            for index, message in enumerate(messages)
            if index not in updated and type(message.get(id_key)) is int and message[id_key] > 0
        }
        ids = list(by_id)
        for start in range(0, len(ids), 20):
            batch = ids[start:start + 20]
            try:
                result = vk_call(method, token, **{argument: ",".join(map(str, batch)), **options})
            except (OSError, http.client.HTTPException, ValueError) as error:
                print(f"Повторное чтение {method}: {error}", file=sys.stderr)
                break
            for full in result["items"]:
                message_id = full.get(id_key)
                if message_id not in batch or full.get("from_id") != peer_id or full.get("peer_id") != peer_id:
                    continue
                index, old = by_id[message_id]
                text = full.get("text")
                if isinstance(text, str) and len(text) > len(old["text"]):
                    old["text"] = text
                    updated.add(index)
    return len(updated)


def expected_part_length(manifest, number):
    size = min(manifest["chunk_bytes"], manifest["archive_bytes"] - (number - 1) * manifest["chunk_bytes"])
    return 4 * ((max(0, size) + 2) // 3)


def incomplete_transfer(files):
    manifest = json.loads(files[MANIFEST])
    count, size, chunk = (manifest.get(key) for key in ("part_count", "archive_bytes", "chunk_bytes"))
    if any(type(value) is not int or value < 1 for value in (count, size, chunk)):
        return False
    if len(files) != count + 1:
        return True
    for number in range(1, count + 1):
        part = files.get(f"part-{number:06d}.txt", "")
        payload = "".join(part.partition("\n")[2].split())
        if len(payload) != expected_part_length(manifest, number):
            return True
    return False


def describe_lengths(lengths):
    return ", ".join(f"{length}×{count}" for length, count in Counter(lengths).most_common(8)) or "нет"


def report_transfer_error(files, spans, message_lengths):
    manifest = json.loads(files[MANIFEST])
    print(
        f"Диагностика ВК. Сообщений отправителя: {len(message_lengths)}. "
        f"Найдено частей: {len(spans)} из {manifest.get('part_count')}. "
        f"Длины в символах (длина×число): {describe_lengths(message_lengths)}.",
        file=sys.stderr,
    )
    archive_bytes = manifest.get("archive_bytes")
    chunk_bytes = manifest.get("chunk_bytes")
    if type(archive_bytes) is not int or type(chunk_bytes) is not int or min(archive_bytes, chunk_bytes) < 1:
        return

    boundaries = [0, *accumulate(message_lengths)]
    reported = 0
    for name in sorted(spans):
        copies = spans[name]
        number = int(name.removeprefix("part-").removesuffix(".txt"))
        expected = expected_part_length(manifest, number)
        payload = "".join(files[name].partition("\n")[2].split())
        if len(payload) == expected and len(copies) == 1 and re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", payload):
            continue
        start, end = copies[-1]
        first = bisect_right(boundaries, start) - 1
        last = bisect_left(boundaries, end)
        print(
            f"{name}: получено {len(payload)} из {expected} символов Base64, "
            f"копий заголовка {len(copies)}, сообщения {first + 1}–{last} "
            f"({describe_lengths(message_lengths[first:last])}).",
            file=sys.stderr,
        )
        reported += 1
        if reported == 3:
            break


def incoming_data(history, peer_id):
    return [
        message for message in history
        if message.get("from_id") == peer_id and message.get("text") and not parse_control(message["text"])
    ]


def latest_round(history, peer_id):
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        if message.get("from_id") != peer_id:
            continue
        control = parse_control(message.get("text") or "")
        if control and control.action in ("BEGIN", "END"):
            later, _, _, _ = find_transfer_files(incoming_data(history[index + 1:], peer_id))
            if MANIFEST in later:
                manifest = json.loads(later[MANIFEST])
                if control.action == "END" or manifest["transfer_id"] != control.round.transfer_id:
                    return None
            return control.round
    return None


def round_message(history, peer_id, transfer_round, actions, *, outgoing=False):
    for message in reversed(history):
        sender = message.get("from_id")
        if outgoing:
            if type(sender) is not int or sender >= 0:
                continue
        elif sender != peer_id:
            continue
        control = parse_control(message.get("text") or "")
        if control and control.round == transfer_round and control.action in actions:
            return control
    return None


def wait_for_round(history, peer_id, token, transfer_round):
    if round_message(history, peer_id, transfer_round, ("END",)):
        return history

    def message_key(message):
        return message.get("conversation_message_id"), message.get("id"), message.get("text")

    latest_key = message_key(history[-1]) if history else None
    checked_key = None
    now = time.monotonic()
    last_change = now
    deadline = now + WAIT_SECONDS
    while now < deadline:
        time.sleep(POLL_SECONDS)
        newest = vk_call("messages.getHistory", token, peer_id=peer_id, count=1, rev=0)["items"]
        now = time.monotonic()
        if not newest:
            continue
        newest_key = message_key(newest[0])
        if newest_key != latest_key:
            latest_key = newest_key
            last_change = now
        ended = round_message(newest, peer_id, transfer_round, ("END",))
        idle = now - last_change >= IDLE_SECONDS
        if ended or (idle and newest_key != checked_key):
            history = read_history(peer_id, token)
            current = latest_round(history, peer_id)
            if current and current.session_id != transfer_round.session_id:
                raise ValueError("В диалоге началась другая пересылка.")
            if round_message(history, peer_id, transfer_round, ("END",)):
                return history
            if idle and round_message(history, peer_id, transfer_round, ("BEGIN",)):
                return history
            checked_key = newest_key
    raise ValueError("За 30 минут не получено продолжение пересылки с Windows.")


def send_feedback(peer_id, token, transfer_round, action):
    text = transfer_round.message(action)
    random_id = (zlib.crc32(f"{peer_id} {text}".encode()) & 0x7fffffff) or 1
    vk_call("messages.send", token, post=True, peer_id=peer_id, random_id=random_id, message=text)


def import_messages(history, peer_id, token, root, transfer_round=None):
    messages = [message.copy() for message in incoming_data(history, peer_id)]
    transfer_id = transfer_round.transfer_id if transfer_round else None
    files, spans, message_lengths, first_message = find_transfer_files(messages, transfer_id)
    if MANIFEST not in files:
        if transfer_round:
            print(f"В текущей пересылке отсутствует {MANIFEST}.", file=sys.stderr)
            return 1, 0
        raise ValueError(f"В диалоге {peer_id} не найдено сообщение с содержимым {MANIFEST}.")

    reread = 0
    if incomplete_transfer(files):
        previews = [message for message in messages[first_message:]
                    if message.get("is_cropped") or len(message["text"]) <= 1000]
        reread = len(previews)
        expanded = expand_messages(peer_id, token, previews)
        if expanded:
            files, spans, message_lengths, _ = find_transfer_files(messages, transfer_id)

    with tempfile.TemporaryDirectory(prefix="vk-receive-") as work:
        inbox = Path(work)
        for name, text in files.items():
            (inbox / name).write_text(text, encoding="utf-8")
        print(f"Собрано файлов пересылки: {len(files)}. Проверяю и распаковываю.", flush=True)
        history_dir = Path.home() / "Documents" / "given_from_windows"
        command = ["bash", root / "import.sh", inbox, "--history-dir", history_dir]
        if transfer_round:
            command.append("--report-bad-part")
        result = subprocess.run(command, capture_output=True, text=True)
        print(result.stdout, end="", flush=True)
        bad_part = None
        for line in result.stderr.splitlines():
            marker = re.fullmatch(r"VK_BAD_PART=([1-9][0-9]*)", line) if transfer_round else None
            if marker:
                bad_part = int(marker[1])
            else:
                print(line, file=sys.stderr)
        if result.returncode:
            if reread:
                print(f"Повторно запрошено коротких сообщений: {reread}, получено более длинных: {expanded}.",
                      file=sys.stderr)
            report_transfer_error(files, spans, message_lengths)
        return result.returncode, bad_part


def receive_automatic(history, peer_id, token, root, transfer_round):
    while transfer_round.number <= MAX_ROUNDS:
        previous = round_message(history, peer_id, transfer_round, ("OK", "RESEND", "ERROR"), outgoing=True)
        if previous and previous.action == "OK":
            print("Fedora уже подтвердила импорт этой пересылки.")
            return 0
        if previous and previous.action == "RESEND":
            syslog.syslog(syslog.LOG_INFO, f"Запрос досылки для попытки {transfer_round.number} уже отправлен.")
            transfer_round = transfer_round.next()
            continue

        syslog.syslog(syslog.LOG_INFO, f"Ожидание сообщений попытки {transfer_round.number}.")
        history = wait_for_round(history, peer_id, token, transfer_round)
        syslog.syslog(syslog.LOG_INFO, f"Проверка частей попытки {transfer_round.number}.")
        status, bad_part = import_messages(history, peer_id, token, root, transfer_round)
        if status == 0:
            try:
                send_feedback(peer_id, token, transfer_round, "OK")
            except (OSError, ValueError) as error:
                syslog.syslog(syslog.LOG_WARNING, "Файлы восстановлены. Подтверждение в ВК отправить не удалось.")
                print(f"Файлы восстановлены. Подтверждение в ВК не отправилось. {error}")
            else:
                syslog.syslog(syslog.LOG_INFO, "Файлы восстановлены. Подтверждение отправлено.")
            return 0
        if bad_part is None or transfer_round.number == MAX_ROUNDS:
            send_feedback(peer_id, token, transfer_round, "ERROR")
            return status
        send_feedback(peer_id, token, transfer_round, f"RESEND {bad_part}")
        request = (f"Запрошена досылка с части {bad_part}." if bad_part else
                   "Запрошена повторная отправка всей выгрузки.")
        syslog.syslog(syslog.LOG_INFO, request)
        print(request, flush=True)
        transfer_round = transfer_round.next()
    raise ValueError("Исчерпаны попытки автоматической досылки.")


def main():
    syslog.openlog("vk-transfer")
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

    syslog.syslog(syslog.LOG_INFO, "Подключение к ВК и чтение истории.")
    peer_id = args.peer_id if args.peer_id is not None else sender_id(sender, token)
    history = read_history(peer_id, token)
    transfer_round = latest_round(history, peer_id)
    if transfer_round:
        return receive_automatic(history, peer_id, token, root, transfer_round)
    status, _ = import_messages(history, peer_id, token, root)
    return status


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, http.client.HTTPException, ValueError, KeyError) as error:
        print(f"Ошибка получения пересылки: {error}", file=sys.stderr)
        sys.exit(1)

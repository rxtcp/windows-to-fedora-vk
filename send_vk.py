#!/usr/bin/env python3
import argparse
from contextlib import suppress
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from vk_transfer_control import IDENTIFIER, MAX_ROUNDS, WAIT_SECONDS, TransferRound, parse_control


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".vk-playwright"
VK_HOSTS = {"vk.ru", "vk.com", "www.vk.ru", "www.vk.com"}
MESSAGE_CHARS = 4000
SEND_TIMEOUT = 30_000
COMPOSER_SELECTOR = (
    '[contenteditable="true"]:not([role="searchbox"], [aria-label*="поиск" i], [aria-label*="search" i]),'
    'textarea[placeholder*="сообщение" i], textarea[placeholder*="message" i], textarea.im_editable'
)
SEND_SELECTOR = (
    'button.im-send-btn, button[data-testid="send-button"], button[title="Отправить"],'
    'button[title="Отправить сообщение"], button[title="Send"], button[title="Send message"]'
)


def chat_peer(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in VK_HOSTS:
        return None

    path = parsed.path.rstrip("/")
    conversation = re.fullmatch(r"/im/convo/(-?[0-9]+)", path)
    if conversation:
        return int(conversation[1])
    if path == "/im":
        peer = parse_qs(parsed.query).get("sel", [""])[0]
        if re.fullmatch(r"-?[0-9]+", peer):
            return int(peer)
    return None


def load_chat_url(argument):
    path = STATE / "chat.txt"
    if argument:
        url = argument.strip()
    elif path.is_file():
        url = path.read_text(encoding="utf-8-sig").strip()
    else:
        url = input("Скопируйте из Edge ссылку на открытый диалог с сообществом ВК: ").strip()
    if not chat_peer(url):
        raise ValueError("Откройте конкретный диалог в ВК и укажите его HTTPS-адрес из строки Edge.")
    return url


def run_export():
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-File", ROOT / "export.ps1"],
        cwd=ROOT, check=True,
    )


def compact_json(header):
    return json.dumps(header, ensure_ascii=True, separators=(",", ":"))


def read_manifest(folder):
    manifest = json.loads((folder / "00-manifest.txt").read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or not re.fullmatch(IDENTIFIER, str(manifest.get("transfer_id"))):
        raise ValueError("В 00-manifest.txt указан неверный идентификатор пересылки.")
    return manifest


def read_export(folder, from_part=None, *, manifest=None):
    if manifest is None:
        manifest = read_manifest(folder)
    part_count = manifest["part_count"]
    if type(part_count) is not int or part_count < 1:
        raise ValueError("В 00-manifest.txt указано неверное количество частей.")

    if from_part is not None and not 1 <= from_part <= part_count:
        raise ValueError(f"Начальная часть должна быть от 1 до {part_count}.")

    stream = [compact_json(manifest)] if from_part is None else []
    for number in range(from_part or 1, part_count + 1):
        path = folder / f"part-{number:06d}.txt"
        line, _, body = path.read_text(encoding="utf-8-sig").partition("\n")
        header = json.loads(line)
        if (header["transfer_id"], header["part"], header["part_count"]) != (
            manifest["transfer_id"], number, part_count,
        ):
            raise ValueError(f"{path.name} не соответствует диагностическому файлу.")
        payload = "".join(body.split())
        if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", payload):
            raise ValueError(f"В {path.name} отсутствуют корректные данные Base64.")
        stream.extend((compact_json(header), payload))
    return "".join(stream)


def composer_text(locator, timeout=None):
    return locator.evaluate("(element) => element.value ?? element.innerText", timeout=timeout)


def chat_text(page, text, *, exact=False):
    outside_editor = page.locator(
        "body :not([contenteditable], [contenteditable] *, [role=textbox], [role=textbox] *, "
        "[role=dialog], [role=dialog] *)"
    )
    return page.get_by_text(text, exact=exact).and_(outside_editor).filter(visible=True)


def send_fragment(page, composer, peer, fragment, expect, playwright_error):
    if chat_peer(page.url) != peer:
        raise ValueError("Открыт другой диалог. Отправка остановлена.")
    if composer_text(composer).strip():
        raise ValueError("В поле сообщения есть черновик. Освободите поле перед запуском.")

    composer.fill(fragment)
    try:
        if composer_text(composer) != fragment:
            raise ValueError("В поле ВК поместился не весь фрагмент. Уменьшите --message-chars.")

        echoes = chat_text(page, fragment, exact=True)
        previous_count = echoes.count()
        send_button = page.get_by_role("button", name=re.compile(
            r"^(?:Отправить(?: сообщение)?|Send(?: message)?)$", re.IGNORECASE,
        )).or_(page.locator(SEND_SELECTOR)).filter(visible=True)

        if chat_peer(page.url) != peer:
            raise ValueError("Открыт другой диалог. Отправка остановлена.")
        button_count = send_button.count()
        if button_count == 1:
            send_button.click(timeout=SEND_TIMEOUT)
        elif button_count == 0:
            composer.press("Enter", timeout=SEND_TIMEOUT)
        else:
            raise ValueError("На странице несколько кнопок отправки. Закройте лишние окна диалога.")

        expect(echoes.nth(previous_count)).to_be_visible(timeout=SEND_TIMEOUT)
        if composer_text(composer).strip():
            raise ValueError("После отправки в редакторе остался текст. Проверьте последнее сообщение.")
    except (AssertionError, ValueError, playwright_error):
        with suppress(playwright_error):
            if chat_peer(page.url) == peer and composer_text(composer, timeout=2000) == fragment:
                composer.fill("", timeout=2000)
        raise


def send_stream(page, composer, peer, stream, message_chars, expect, playwright_error):
    total = (len(stream) + message_chars - 1) // message_chars
    for number, start in enumerate(range(0, len(stream), message_chars), 1):
        try:
            send_fragment(page, composer, peer, stream[start:start + message_chars], expect, playwright_error)
        except AssertionError as error:
            raise ValueError(
                f"Фрагмент {number}/{total} не подтверждён в чате. Проверьте последнее сообщение."
            ) from error
        except (playwright_error, ValueError) as error:
            raise ValueError(f"Остановка на фрагменте {number}/{total}. {error}") from error
        print(f"Отправлено и проверено {number}/{total}.", flush=True)


def wait_for_feedback(page, peer, transfer_round):
    prefix = re.escape(transfer_round.message(""))
    pattern = re.compile(rf"^{prefix}(?:OK|ERROR|RESEND (?:0|[1-9][0-9]{{0,9}}))$")
    locator = chat_text(page, pattern).last
    locator.wait_for(state="visible", timeout=WAIT_SECONDS * 1000)
    if chat_peer(page.url) != peer:
        raise ValueError("Открыт другой диалог. Отправка остановлена.")
    feedback = parse_control(locator.inner_text())
    if feedback is None or feedback.round != transfer_round:
        raise ValueError("Получено неверное подтверждение от Fedora.")
    return feedback


def send_in_edge(chat_url, stream, message_chars, *, manifest=None, export_folder=None):
    try:
        from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, expect, sync_playwright
    except ModuleNotFoundError as error:
        raise ValueError(f'Установите Playwright в PowerShell командой & "{sys.executable}" -m pip install playwright.') from error

    peer = chat_peer(chat_url)
    transfer_round = TransferRound(manifest["transfer_id"], uuid4().hex, 1) if manifest else None
    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                STATE / "edge", channel="msedge", headless=False,
            )
        except PlaywrightError as error:
            raise ValueError(f"Не удалось открыть Microsoft Edge: {error}") from error

        try:
            page = context.pages[0] if context.pages else context.new_page()
            print("Если ВК попросит войти, войдите в Edge и откройте нужный диалог.", flush=True)
            page.goto(chat_url, wait_until="domcontentloaded")
            page.wait_for_url(lambda url: chat_peer(url) == peer, timeout=180_000)
            composer = page.locator(COMPOSER_SELECTOR).filter(visible=True)
            expect(composer).to_have_count(1, timeout=180_000)
            (STATE / "chat.txt").write_text(chat_url + "\n", encoding="utf-8")

            if transfer_round is None:
                send_stream(page, composer, peer, stream, message_chars, expect, PlaywrightError)
                return

            for _ in range(MAX_ROUNDS):
                send_fragment(page, composer, peer, transfer_round.message("BEGIN"), expect, PlaywrightError)
                try:
                    send_stream(page, composer, peer, stream, message_chars, expect, PlaywrightError)
                except ValueError as error:
                    print(error, file=sys.stderr, flush=True)
                if chat_peer(page.url) != peer:
                    raise ValueError("Открыт другой диалог. Отправка остановлена.")
                try:
                    send_fragment(page, composer, peer, transfer_round.message("END"), expect, PlaywrightError)
                except (AssertionError, PlaywrightError, ValueError):
                    print("Fedora проверит полученные сообщения, когда отправка остановится.", flush=True)

                if transfer_round.number == 1:
                    print("На Fedora нажмите «Импорт из Windows». Оставьте Edge и этот скрипт открытыми.", flush=True)
                try:
                    feedback = wait_for_feedback(page, peer, transfer_round)
                except PlaywrightTimeout as error:
                    raise ValueError("За 30 минут подтверждение от Fedora не получено.") from error
                if feedback.action == "OK":
                    return
                if feedback.action == "ERROR":
                    raise ValueError("Fedora не смогла завершить импорт. Проверьте уведомление на Fedora.")
                if transfer_round.number == MAX_ROUNDS:
                    raise ValueError("Исчерпаны попытки автоматической досылки. Проверьте уведомление на Fedora.")

                part = feedback.part or None
                stream = read_export(export_folder, part, manifest=manifest)
                print(f"Fedora запросила досылку с части {part}." if part else
                      "Fedora запросила повтор всей выгрузки.", flush=True)
                transfer_round = transfer_round.next()
        except (AssertionError, PlaywrightError) as error:
            raise ValueError(
                "Не удалось открыть нужный диалог или найти поле ввода. Проверьте Edge и адрес диалога."
            ) from error
        finally:
            context.close()


def main():
    parser = argparse.ArgumentParser(description="Отправить выгрузку текстовыми сообщениями через Edge.")
    parser.add_argument("--chat-url", help="HTTPS-адрес открытого диалога ВК.")
    parser.add_argument("--message-chars", type=int, default=MESSAGE_CHARS, help="Символов в сообщении.")
    parser.add_argument("--existing-export", action="store_true", help="Использовать текущий ready_to_exports.")
    parser.add_argument("--from-part", type=int, help="Дослать с указанной части до конца. Требует --existing-export.")
    parser.add_argument("--await-import", action="store_true", help="Дождаться проверки на Fedora и автоматически дослать недостающие части.")
    args = parser.parse_args()
    if args.message_chars < 1:
        parser.error("--message-chars должен быть положительным числом.")
    if args.from_part is not None and not args.existing_export:
        parser.error("--from-part требует --existing-export.")

    chat_url = load_chat_url(args.chat_url)
    if args.await_import and chat_peer(chat_url) >= 0:
        parser.error("Для автоматической досылки укажите диалог с сообществом ВК.")
    if not args.existing_export:
        run_export()
    folder = ROOT / "ready_to_exports"
    manifest = read_manifest(folder)
    stream = read_export(folder, args.from_part, manifest=manifest)
    STATE.mkdir(exist_ok=True)
    if args.await_import:
        send_in_edge(chat_url, stream, args.message_chars, manifest=manifest, export_folder=folder)
        print("Fedora подтвердила проверку и распаковку.")
    else:
        send_in_edge(chat_url, stream, args.message_chars)
        print("Выгрузка отправлена. На Fedora нажмите «Импорт из Windows».")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Ошибка отправки: {error}", file=sys.stderr)
        sys.exit(1)

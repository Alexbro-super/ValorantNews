# meta developer: @inanela
# meta pic: https://img.icons8.com/color/512/valorant.png
# meta banner: https://i.imgur.com/valorant_banner.png
# meta version: 1.0.6
# scope: hikka_only
# scope: hikka_min 1.6.0

"""
    ╔══════════════════════════════════╗
    ║   Valorant News → BB Code       ║
    ║   Version: 1.0.6                ║
    ║   Мониторинг каналов Valorant   ║
    ║   + Gemini перефразирование     ║
    ║   + Загрузка медиа на Imgur     ║
    ║   + BB-код для форума           ║
    ╚══════════════════════════════════╝
"""

import logging
import asyncio
import os
import tempfile
import uuid
import re
from collections import deque
import aiohttp
from telethon.tl.types import Message, MessageMediaPhoto, MessageMediaDocument
from telethon import events
from .. import loader, utils

logger = logging.getLogger(__name__)

IMGUR_UPLOAD_URL = "https://imgur.com/upload"


@loader.tds
class ValorantNewsMod(loader.Module):
    """Мониторинг Valorant каналов → Gemini перефразирование → BB-код для форума"""

    strings = {
        "name": "ValorantNews",
        "no_api_key": (
            "❌ <b>Google Gemini API ключ не установлен!</b>\n"
            "Установи через <code>.cfg ValorantNews</code>"
        ),
        "no_channels": (
            "❌ <b>Каналы для мониторинга не указаны!</b>\n"
            "Установи через <code>.cfg ValorantNews</code>"
        ),
        "monitoring_started": "✅ <b>Мониторинг Valorant новостей запущен!</b>",
        "monitoring_stopped": "🛑 <b>Мониторинг остановлен.</b>",
        "status_on": "🟢 <b>Мониторинг активен</b>",
        "status_off": "🔴 <b>Мониторинг неактивен</b>",
        "processing": "⏳ <b>Обрабатываю новость через Gemini...</b>",
        "error_gemini": "❌ <b>Ошибка Gemini:</b> <code>{}</code>",
        "cfg_api_key": "Google Gemini API ключ (получи на aistudio.google.com)",
        "cfg_channels": "Список каналов для мониторинга (юзернеймы или ID через запятую)",
        "cfg_gemini_model": "Модель Gemini (gemini-2.0-flash, gemini-1.5-pro и т.д.)",
        "cfg_custom_prompt": "Дополнительные инструкции для Gemini (необязательно)",
        "cfg_max_examples": "Сколько примеров тем отправлять в Gemini",
    }

    strings_ru = strings

    __version__ = "1.0.6"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue(
                "api_key",
                "",
                lambda: self.strings["cfg_api_key"],
            ),
            loader.ConfigValue(
                "channels",
                "valorant_news,PlayVALORANT,ValorantUpdates",
                lambda: self.strings["cfg_channels"],
            ),
            loader.ConfigValue(
                "gemini_model",
                "gemini-2.0-flash",
                lambda: self.strings["cfg_gemini_model"],
            ),
            loader.ConfigValue(
                "custom_prompt",
                "",
                lambda: self.strings["cfg_custom_prompt"],
            ),
            loader.ConfigValue(
                "max_examples",
                30,
                lambda: self.strings["cfg_max_examples"],
            ),
        )
        self._monitoring = False
        self._handler = None
        self._processed_groups = set()
        self._processed_groups_queue = deque(maxlen=500)
        self._seen_news = set()
        self._seen_news_queue = deque(maxlen=1000)
        self._pending_albums = {}

    def _remember_seen_news(self, text_key: str):
        if not text_key or text_key in self._seen_news:
            return

        if len(self._seen_news_queue) == self._seen_news_queue.maxlen:
            old = self._seen_news_queue.popleft()
            self._seen_news.discard(old)

        self._seen_news_queue.append(text_key)
        self._seen_news.add(text_key)

    def _remember_processed_group(self, gid):
        if gid in self._processed_groups:
            return

        if len(self._processed_groups_queue) == self._processed_groups_queue.maxlen:
            old = self._processed_groups_queue.popleft()
            self._processed_groups.discard(old)

        self._processed_groups_queue.append(gid)
        self._processed_groups.add(gid)

    async def client_ready(self, client, db):
        self._client = client
        self._db = db
        self._me = await client.get_me()
        if self._db.get(self.strings["name"], "auto_start", False):
            await self._start_monitoring()

    async def on_unload(self):
        await self._stop_monitoring()

    # ═══════════════════════════════════
    #           КОМАНДЫ
    # ═══════════════════════════════════

    async def valstartcmd(self, message: Message):
        """Запустить мониторинг Valorant каналов"""
        if not self.config["api_key"]:
            await utils.answer(message, self.strings["no_api_key"])
            return

        if not self.config["channels"]:
            await utils.answer(message, self.strings["no_channels"])
            return

        await self._start_monitoring()
        self._db.set(self.strings["name"], "auto_start", True)
        await utils.answer(message, self.strings["monitoring_started"])

    async def valstopcmd(self, message: Message):
        """Остановить мониторинг"""
        await self._stop_monitoring()
        self._db.set(self.strings["name"], "auto_start", False)
        await utils.answer(message, self.strings["monitoring_stopped"])

    async def valstatuscmd(self, message: Message):
        """Статус мониторинга"""
        channels = [
            c.strip()
            for c in self.config["channels"].split(",")
            if c.strip()
        ]

        status = self.strings["status_on"] if self._monitoring else self.strings["status_off"]
        examples_count = len(self._db.get(self.strings["name"], "examples", []))
        max_ex = int(self.config["max_examples"])

        text = (
            f"📊 <b>Valorant News Monitor v{self.__version__}</b>\n\n"
            f"{status}\n\n"
            f"📡 <b>Каналы:</b>\n"
        )
        for ch in channels:
            text += f"  • <code>{ch}</code>\n"

        text += (
            f"\n🤖 <b>Модель:</b> <code>{self.config['gemini_model']}</code>\n"
            f"🔑 <b>Gemini Key:</b> {'✅' if self.config['api_key'] else '❌'}\n"
            f"🖼 <b>Загрузка:</b> только фото (Imgur)\n"
            f"📝 <b>Примеры тем:</b> {examples_count} шт. (используется до {max_ex})"
        )

        await utils.answer(message, text)

    async def valtestcmd(self, message: Message):
        """Тест — отправить тестовую новость для проверки"""
        if not self.config["api_key"]:
            await utils.answer(message, self.strings["no_api_key"])
            return

        test_text = (
            "VALORANT Patch Notes 9.06\n\n"
            "Riot Games выпустила обновление 9.06 для VALORANT. "
            "В патче были внесены изменения в баланс агентов: "
            "Jett получила нерф ультимейта, а Omen был усилен — "
            "его способность Shrouded Step теперь имеет увеличенную дальность. "
            "Также была исправлена карта Lotus — убраны некоторые баги с текстурами. "
            "Ranked система получила обновление: теперь RR начисляется более справедливо."
        )

        await self._send_news_to_bot(test_text, "Тестовый канал", None, [])
        await utils.answer(message, "✅ <b>Тестовая новость отправлена в бота!</b>")

    async def valbbcmd(self, message: Message):
        """Перефразировать в BB-код. Ответь на сообщение/альбом: .valbb"""
        args = utils.get_args_raw(message)
        reply = await message.get_reply_message()

        text = args or (reply.raw_text if reply else None)

        if not text and not (reply and reply.media):
            await utils.answer(
                message,
                "❌ <b>Укажи текст или ответь на сообщение!</b>\n"
                "Использование: <code>.valbb текст</code> или реплай на пост"
            )
            return

        if not text:
            text = ""

        if not self.config["api_key"]:
            await utils.answer(message, self.strings["no_api_key"])
            return

        await utils.answer(message, self.strings["processing"])

        # Собираем все сообщения (альбом или одиночное)
        reply_messages = [reply] if reply else []

        if reply and reply.grouped_id:
            # Это часть альбома — собираем все сообщения группы
            try:
                chat_id = reply.chat_id
                album_msgs = []
                async for msg in self._client.iter_messages(
                    chat_id,
                    min_id=reply.id - 15,
                    max_id=reply.id + 15,
                    limit=30,
                ):
                    if msg.grouped_id == reply.grouped_id:
                        album_msgs.append(msg)

                if album_msgs:
                    reply_messages = sorted(album_msgs, key=lambda m: m.id)
                    # Собираем текст из всех сообщений альбома
                    if not text:
                        for msg in reply_messages:
                            if msg.raw_text:
                                text = msg.raw_text
                                break
            except Exception as e:
                logger.warning(f"ValorantNews valbb: ошибка сбора альбома: {e}")

        # Скачиваем и загружаем все медиа
        media_urls = []
        temp_files = []
        failed_media = 0

        try:
            media_messages = [m for m in reply_messages if m and m.media]

            if media_messages:
                file_paths_with_type = []

                for i, msg in enumerate(media_messages, 1):
                    try:
                        await utils.answer(
                            message,
                            f"📥 <b>Скачиваю медиа {i}/{len(media_messages)}...</b>"
                        )
                        path, mtype = await self._download_media_to_temp(msg)
                        if path:
                            temp_files.append(path)
                            file_paths_with_type.append({"path": path, "type": mtype})
                        else:
                            failed_media += 1
                    except Exception as e:
                        failed_media += 1
                        logger.warning(f"ValorantNews valbb: ошибка скачивания медиа {i}: {e}")

                if file_paths_with_type:
                    await utils.answer(
                        message,
                        f"🖼 <b>Загружаю {len(file_paths_with_type)} медиа на Imgur...</b>"
                    )
                    imgur_results = await self._upload_media_to_imgur(
                        [fp["path"] for fp in file_paths_with_type]
                    )
                    for fp, result in zip(file_paths_with_type, imgur_results):
                        direct = result.get("direct")
                        album = result.get("album")
                        url = direct or album
                        if url:
                            media_urls.append({"url": url, "type": fp["type"]})
                        else:
                            failed_media += 1

            # Генерируем BB-код
            await utils.answer(message, "⏳ <b>Генерирую BB-код через Gemini...</b>")
            result = await self._process_with_gemini(text, media_urls)
        finally:
            for f in temp_files:
                self._safe_delete(f)

        # Показываем результат
        if result:
            lines = result.strip().split("\n", 1)
            title = lines[0].strip()
            body = lines[1].strip() if len(lines) > 1 else ""

            final_text = "✅ <b>BB-код готов!</b>"

            uploaded_photos = sum(1 for m in media_urls if m["type"] == "photo")
            if uploaded_photos:
                final_text += f"\n🖼 <b>Фото загружено:</b> {uploaded_photos}"
            if failed_media:
                final_text += f"\n⚠️ <b>Не удалось загрузить:</b> {failed_media}"

            final_text += (
                f"\n\n<b>📌 Заголовок:</b>\n"
                f"<blockquote>{utils.escape_html(title)}</blockquote>"
            )
            final_text += (
                f"\n<b>📝 Тело поста:</b>\n"
                f"<pre>{utils.escape_html(body)}</pre>"
            )

            if len(final_text) > 4000:
                await utils.answer(
                    message,
                    f"✅ <b>BB-код готов!</b>\n\n"
                    f"<b>📌 Заголовок:</b>\n"
                    f"<blockquote>{utils.escape_html(title)}</blockquote>"
                )
                chunks = self._split_text(body, 3500)
                for chunk in chunks:
                    try:
                        await self._client.send_message(
                            self._me.id,
                            f"<pre>{utils.escape_html(chunk)}</pre>",
                            parse_mode="html",
                        )
                    except Exception as e:
                        logger.error(f"ValorantNews valbb: ошибка отправки: {e}")
            else:
                await utils.answer(message, final_text)
        else:
            await utils.answer(message, self.strings["error_gemini"].format("Нет ответа"))

    async def vallearncmd(self, message: Message):
        """Загрузить примеры тем из .txt файла. Ответь на файл: .vallearn"""
        reply = await message.get_reply_message()

        if not reply or not reply.file:
            await utils.answer(
                message,
                "❌ <b>Ответь на .txt файл с примерами тем!</b>\n"
                "Использование: ответь на файл командой <code>.vallearn</code>"
            )
            return

        await utils.answer(message, "⏳ <b>Загружаю примеры тем...</b>")

        try:
            file_bytes = await self._client.download_media(reply, bytes)
            text = file_bytes.decode("utf-8", errors="ignore")
        except Exception as e:
            await utils.answer(message, f"❌ <b>Ошибка чтения файла:</b> <code>{e}</code>")
            return

        examples = []

        pattern = re.compile(r"(---\s*Тема:.*?---\s*\n)(.*?)(?=---\s*Тема:|$)", re.DOTALL)
        matches = pattern.findall(text)

        if matches:
            for header, body in matches:
                title_match = re.search(r"---\s*Тема:\s*(.*?)\s*(?:\(ID:.*?\))?\s*---", header)
                title = title_match.group(1).strip() if title_match else ""
                body = body.strip()
                if body or title:
                    example_text = f"{title}\n\n{body}" if title and body else (title or body)
                    examples.append(example_text)
        else:
            raw_examples = text.split("\n\n\n")
            if len(raw_examples) <= 1:
                raw_examples = text.split("\n\n")
            for ex in raw_examples:
                ex = ex.strip()
                if ex and len(ex) > 20:
                    examples.append(ex)

        if not examples:
            examples = [text.strip()]

        self._db.set(self.strings["name"], "examples", examples)

        max_ex = int(self.config["max_examples"])
        used = min(len(examples), max_ex)
        await utils.answer(
            message,
            f"✅ <b>Загружено {len(examples)} примеров тем!</b>\n"
            f"📤 <b>В Gemini будет отправляться:</b> {used} из {len(examples)}\n"
            f"⚙️ Лимит меняется в <code>.cfg ValorantNews</code> → <b>max_examples</b>"
        )

    async def valclearexamplescmd(self, message: Message):
        """Очистить загруженные примеры тем"""
        self._db.set(self.strings["name"], "examples", [])
        await utils.answer(message, "✅ <b>Примеры тем очищены.</b>")

    async def valpreviewcmd(self, message: Message):
        """Показать пример который отправляется в Gemini. .valpreview [номер]"""
        examples = self._db.get(self.strings["name"], "examples", [])

        if not examples:
            await utils.answer(
                message,
                "❌ <b>Примеры не загружены.</b>\n"
                "Используй <code>.vallearn</code> чтобы загрузить."
            )
            return

        max_ex = int(self.config["max_examples"])
        total = len(examples)
        used = min(total, max_ex)

        args = utils.get_args_raw(message)
        try:
            idx = int(args.strip()) - 1 if args.strip() else 0
            idx = max(0, min(idx, total - 1))
        except ValueError:
            idx = 0

        example = examples[idx]

        await utils.answer(
            message,
            f"📝 <b>Пример {idx + 1} из {total} (используется до {used}):</b>\n\n"
            f"<pre>{utils.escape_html(example[:2000])}</pre>"
            + ("\n<i>...обрезано до 2000 символов</i>" if len(example) > 2000 else "")
        )

    # ═══════════════════════════════════
    #       МОНИТОРИНГ КАНАЛОВ
    # ═══════════════════════════════════

    async def _start_monitoring(self):
        if self._monitoring:
            return

        channels = [
            c.strip()
            for c in self.config["channels"].split(",")
            if c.strip()
        ]

        if not channels:
            return

        channel_entities = []
        for ch in channels:
            try:
                if ch.lstrip("-").isdigit():
                    entity = await self._client.get_entity(int(ch))
                else:
                    entity = await self._client.get_entity(ch)
                channel_entities.append(entity)
                logger.info(f"ValorantNews: подключён к каналу {ch}")
            except Exception as e:
                logger.warning(f"ValorantNews: не удалось подключиться к {ch}: {e}")

        if not channel_entities:
            logger.error("ValorantNews: не удалось подключиться ни к одному каналу")
            return

        channel_ids = [e.id for e in channel_entities]

        @self._client.on(events.NewMessage(chats=channel_ids))
        async def handler(event):
            await self._on_new_post(event)

        self._handler = handler
        self._monitoring = True
        logger.info(f"ValorantNews: мониторинг запущен для {len(channel_ids)} каналов")

    async def _stop_monitoring(self):
        if self._handler:
            self._client.remove_event_handler(self._handler)
            self._handler = None
        self._monitoring = False
        logger.info("ValorantNews: мониторинг остановлен")

    async def _on_new_post(self, event):
        """Обработка нового поста из канала"""
        message = event.message

        # Альбом — собираем все сообщения группы
        if message.grouped_id:
            gid = message.grouped_id
            if gid in self._processed_groups:
                return

            if gid not in self._pending_albums:
                self._pending_albums[gid] = [message]
                asyncio.create_task(self._process_album_delayed(gid, event))
            else:
                self._pending_albums[gid].append(message)
            return

        # Одиночное сообщение
        text = message.raw_text or message.text or ""

        # Дедупликация по тексту
        text_key = text.strip()[:100]
        if text_key and text_key in self._seen_news:
            return
        if text_key:
            self._remember_seen_news(text_key)

        # Определяем тип медиа
        media_refs = []
        if message.media:
            mtype = self._detect_media_type(message)
            if mtype:
                media_refs.append({"msg_id": message.id, "type": mtype})

        if not text.strip() and not media_refs:
            return

        try:
            chat = await event.get_chat()
            channel_name = getattr(chat, "title", "Неизвестный канал")
            chat_id = chat.id
        except Exception:
            channel_name = "Неизвестный канал"
            chat_id = message.chat_id

        await self._send_news_to_bot(text, channel_name, chat_id, media_refs)

    async def _process_album_delayed(self, gid, event):
        """Ждём все сообщения альбома, потом обрабатываем"""
        await asyncio.sleep(3)

        self._remember_processed_group(gid)

        messages = self._pending_albums.pop(gid, [])
        if not messages:
            return

        # Собираем текст из любого сообщения альбома
        text = ""
        for msg in messages:
            if msg.raw_text:
                text = msg.raw_text
                break

        # Дедупликация по тексту
        text_key = text.strip()[:100]
        if text_key and text_key in self._seen_news:
            return
        if text_key:
            self._remember_seen_news(text_key)

        # Собираем медиа из всех сообщений альбома
        chat_id = messages[0].chat_id
        media_refs = []
        for msg in messages:
            if msg.media:
                mtype = self._detect_media_type(msg)
                if mtype:
                    media_refs.append({"msg_id": msg.id, "type": mtype})

        if not text.strip() and not media_refs:
            return

        try:
            chat = await event.get_chat()
            channel_name = getattr(chat, "title", "Неизвестный канал")
        except Exception:
            channel_name = "Неизвестный канал"

        await self._send_news_to_bot(text, channel_name, chat_id, media_refs)

    @staticmethod
    def _detect_media_type(message):
        """Определяет тип медиа: photo или None (видео игнорируется)"""
        if isinstance(message.media, MessageMediaPhoto):
            return "photo"
        if isinstance(message.media, MessageMediaDocument):
            # Видео пропускаем — слишком долго грузится на Imgur
            if message.video or message.gif:
                return None
            if message.file and message.file.mime_type:
                mime = message.file.mime_type
                if mime.startswith("image/"):
                    return "photo"
                # Видео игнорируем
        return None

    # ═══════════════════════════════════
    #    СКАЧИВАНИЕ И ЗАГРУЗКА МЕДИА
    # ═══════════════════════════════════

    async def _download_media_to_temp(self, message) -> tuple:
        """Скачивает фото из сообщения во временный файл.
        Возвращает (путь, тип) или (None, None). Видео игнорируется."""
        try:
            if isinstance(message.media, MessageMediaPhoto):
                ext = ".jpg"
                media_type = "photo"
            elif message.video or message.gif:
                # Видео пропускаем
                return None, None
            elif isinstance(message.media, MessageMediaDocument):
                if message.file and message.file.mime_type:
                    mime = message.file.mime_type
                    if mime.startswith("image/"):
                        ext_map = {
                            "image/jpeg": ".jpg",
                            "image/png": ".png",
                            "image/gif": ".gif",
                            "image/webp": ".webp",
                        }
                        ext = ext_map.get(mime, ".jpg")
                        media_type = "photo"
                    else:
                        # Видео и прочее пропускаем
                        return None, None
                else:
                    return None, None
            else:
                return None, None

            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
            tmp_path = tmp.name
            tmp.close()

            await self._client.download_media(message, tmp_path)

            if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
                self._safe_delete(tmp_path)
                return None, None

            return tmp_path, media_type

        except Exception as e:
            logger.error(f"ValorantNews: ошибка скачивания медиа: {e}")
            return None, None

    async def _upload_media_to_imgur(self, file_paths: list) -> list:
        """Загружает фото на Imgur через Playwright.
        Возвращает список {"album": ..., "direct": ...}"""
        results = []

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.error(
                "ValorantNews: playwright не установлен! "
                "pip install playwright && playwright install chromium"
            )
            return [{"album": None, "direct": None} for _ in file_paths]

        for file_path in file_paths:
            album_link = None
            direct_link = None

            # Проверяем размер файла
            try:
                file_size = os.path.getsize(file_path)
                file_size_mb = file_size / (1024 * 1024)
                logger.info(
                    f"ValorantNews: файл {os.path.basename(file_path)}, "
                    f"размер: {file_size_mb:.1f} MB"
                )
                
                if file_size_mb > 20:
                    logger.error(
                        f"ValorantNews: файл слишком большой "
                        f"({file_size_mb:.1f} MB > 20 MB)"
                    )
                    results.append({"album": None, "direct": None})
                    continue
            except Exception as e:
                logger.warning(f"ValorantNews: не удалось проверить размер: {e}")

            # 3 попытки на каждый файл
            for attempt in range(3):
                try:
                    async with async_playwright() as p:
                        browser = await p.chromium.launch(
                            headless=True,
                            args=["--no-sandbox", "--disable-dev-shm-usage"],
                        )
                        page = await browser.new_page(
                            viewport={"width": 1280, "height": 720}
                        )

                        logger.info(
                            f"ValorantNews: [попытка {attempt+1}/3] "
                            f"открываю imgur.com/upload..."
                        )
                        
                        await page.goto(
                            IMGUR_UPLOAD_URL,
                            wait_until="load",
                            timeout=20000,
                        )
                        await asyncio.sleep(3)

                        logger.info(f"ValorantNews: выбираю файл {os.path.basename(file_path)}...")
                        try:
                            file_input = page.locator('input[type="file"]')
                            await file_input.set_input_files(file_path)
                            logger.info("ValorantNews: файл выбран, жду загрузку...")
                        except Exception as e:
                            logger.error(f"ValorantNews: ошибка set_input_files: {e}")
                            await browser.close()
                            if attempt < 2:
                                await asyncio.sleep(3)
                            continue

                        # Ждём загрузки фото (6 сек достаточно)
                        await asyncio.sleep(6)

                        # Ищем album_link
                        try:
                            inputs = page.locator("input[readonly]")
                            count = await inputs.count()
                            logger.info(f"ValorantNews: найдено {count} input[readonly]")
                            for i in range(count):
                                try:
                                    val = await inputs.nth(i).input_value()
                                    if val and "imgur.com" in val:
                                        album_link = val
                                        logger.info(f"ValorantNews: album_link = {val}")
                                        break
                                except Exception:
                                    pass
                        except Exception as e:
                            logger.warning(f"ValorantNews: ошибка поиска input[readonly]: {e}")

                        # Ищем direct_link
                        try:
                            page_content = await page.content()
                            direct_urls = re.findall(
                                r"https://i\.imgur\.com/[a-zA-Z0-9_-]+\."
                                r"(?:jpeg|jpg|png|gif|webp)",
                                page_content,
                            )
                            if direct_urls:
                                direct_link = direct_urls[0]
                                logger.info(f"ValorantNews: direct_link = {direct_link}")
                        except Exception as e:
                            logger.warning(f"ValorantNews: direct_link не найден: {e}")

                        await browser.close()

                        if album_link or direct_link:
                            logger.info(
                                f"ValorantNews: загрузка завершена. "
                                f"album={album_link}, direct={direct_link}"
                            )
                            break

                        logger.warning(
                            f"ValorantNews: Imgur не вернул ссылку "
                            f"(попытка {attempt + 1}/3)"
                        )

                except Exception as e:
                    logger.error(
                        f"ValorantNews: ошибка загрузки "
                        f"({os.path.basename(file_path)}, попытка {attempt + 1}/3): {e}"
                    )

                if attempt < 2:
                    await asyncio.sleep(3)

            results.append({"album": album_link, "direct": direct_link})

        return results

    @staticmethod
    def _extract_imgur_id(url: str) -> str:
        """Извлекает ID из Imgur URL."""
        if not url:
            return None
        m = re.search(r"imgur\.com/(?:a/)?([a-zA-Z0-9]+)", url)
        if m:
            img_id = m.group(1)
            img_id = re.sub(r"\.\w+$", "", img_id)
            return img_id
        return None

    @staticmethod
    def _safe_delete(path):
        """Безопасно удаляет файл"""
        try:
            if path and os.path.exists(path):
                os.unlink(path)
        except Exception:
            pass

    # ═══════════════════════════════════
    #        ОТПРАВКА В БОТА
    # ═══════════════════════════════════

    async def _send_news_to_bot(
        self, text: str, channel_name: str, chat_id, media_refs: list
    ):
        """Отправляет новость в инлайн-бота с кнопками"""
        news_id = str(uuid.uuid4())[:12]

        self._db.set(
            self.strings["name"],
            f"news_{news_id}",
            {
                "text": text,
                "channel": channel_name,
                "chat_id": chat_id,
                "media_refs": media_refs,
            },
        )

        preview_text = text[:500] + ("..." if len(text) > 500 else "")

        photo_count = sum(1 for r in media_refs if r["type"] == "photo")
        media_info = ""
        if photo_count:
            media_info += f"\n🖼 <b>Фото:</b> {photo_count}"

        markup = [
            [
                {
                    "text": "✅ Принять",
                    "callback": self._inline_accept,
                    "args": (news_id,),
                },
                {
                    "text": "❌ Отклонить",
                    "callback": self._inline_reject,
                    "args": (news_id,),
                },
            ],
        ]

        await self.inline.bot.send_message(
            self._me.id,
            (
                f"📰 <b>Новая новость Valorant!</b>\n"
                f"📡 <b>Канал:</b> {utils.escape_html(channel_name)}"
                f"{media_info}\n\n"
                f"<blockquote>{utils.escape_html(preview_text)}</blockquote>"
            ),
            reply_markup=self.inline.generate_markup(markup),
            parse_mode="HTML",
        )

    # ═══════════════════════════════════
    #        ИНЛАЙН КНОПКИ
    # ═══════════════════════════════════

    async def _inline_accept(self, call, news_id: str):
        """Обработка нажатия кнопки ✅"""
        news_data = self._db.get(self.strings["name"], f"news_{news_id}")

        if not news_data:
            await call.edit("❌ <b>Новость не найдена (возможно, истекла).</b>")
            return

        media_refs = news_data.get("media_refs", [])
        chat_id = news_data.get("chat_id")
        has_media = len(media_refs) > 0

        media_urls = []
        failed_media = 0
        temp_files = []

        try:
            if has_media and chat_id:
                await call.edit(
                    f"📰 <b>Новость Valorant</b>\n"
                    f"📡 <b>Канал:</b> {utils.escape_html(news_data['channel'])}\n\n"
                    f"📥 <b>Скачиваю {len(media_refs)} медиа из канала...</b>"
                )

                file_paths_with_type = []

                for i, ref in enumerate(media_refs):
                    try:
                        msg = await self._client.get_messages(
                            chat_id, ids=ref["msg_id"]
                        )
                        if not msg or not msg.media:
                            failed_media += 1
                            continue

                        await call.edit(
                            f"📰 <b>Новость Valorant</b>\n"
                            f"📡 <b>Канал:</b> {utils.escape_html(news_data['channel'])}\n\n"
                            f"📥 <b>Скачиваю медиа {i + 1}/{len(media_refs)}...</b>"
                        )

                        path, mtype = await self._download_media_to_temp(msg)
                        if path:
                            temp_files.append(path)
                            file_paths_with_type.append(
                                {"path": path, "type": mtype}
                            )
                        else:
                            failed_media += 1
                    except Exception as e:
                        failed_media += 1
                        logger.error(
                            f"ValorantNews: ошибка скачивания медиа {i + 1}: {e}"
                        )

                if file_paths_with_type:
                    await call.edit(
                        f"📰 <b>Новость Valorant</b>\n"
                        f"📡 <b>Канал:</b> {utils.escape_html(news_data['channel'])}\n\n"
                        f"🖼 <b>Загружаю {len(file_paths_with_type)} медиа на Imgur...</b>"
                    )

                    imgur_results = await self._upload_media_to_imgur(
                        [fp["path"] for fp in file_paths_with_type]
                    )

                    for fp, result in zip(file_paths_with_type, imgur_results):
                        direct = result.get("direct")
                        album = result.get("album")
                        url = direct or album
                        if url:
                            media_urls.append({"url": url, "type": fp["type"]})
                        else:
                            failed_media += 1

            await call.edit(
                f"📰 <b>Новость Valorant</b>\n"
                f"📡 <b>Канал:</b> {utils.escape_html(news_data['channel'])}\n\n"
                f"⏳ <b>Генерирую BB-код через Gemini...</b>"
            )

            result = await self._process_with_gemini(news_data["text"], media_urls)
        finally:
            for f in temp_files:
                self._safe_delete(f)

        if result:
            lines = result.strip().split("\n", 1)
            title = lines[0].strip()
            body = lines[1].strip() if len(lines) > 1 else ""

            final_text = (
                f"✅ <b>BB-код готов!</b>\n"
                f"📡 <b>Канал:</b> {utils.escape_html(news_data['channel'])}"
            )

            uploaded_photos = sum(
                1 for m in media_urls if m["type"] == "photo"
            )
            if uploaded_photos:
                final_text += f"\n🖼 <b>Фото загружено:</b> {uploaded_photos}"
            if failed_media:
                final_text += (
                    f"\n⚠️ <b>Не удалось загрузить:</b> {failed_media}"
                )

            final_text += (
                f"\n\n<b>📌 Заголовок темы:</b>\n"
                f"<blockquote>{utils.escape_html(title)}</blockquote>"
            )
            final_text += (
                f"\n<b>📝 Тело поста:</b>\n"
                f"<pre>{utils.escape_html(body)}</pre>"
            )

            if len(final_text) > 4000:
                await call.edit(
                    f"✅ <b>BB-код готов!</b>\n"
                    f"📡 <b>Канал:</b> "
                    f"{utils.escape_html(news_data['channel'])}\n\n"
                    f"<b>📌 Заголовок темы:</b>\n"
                    f"<blockquote>{utils.escape_html(title)}</blockquote>"
                )
                chunks = self._split_text(body, 3500)
                for chunk in chunks:
                    try:
                        await self._client.send_message(
                            self._me.id,
                            f"<pre>{utils.escape_html(chunk)}</pre>",
                            parse_mode="html",
                        )
                    except Exception as e:
                        logger.error(
                            f"ValorantNews: ошибка отправки чанка: {e}"
                        )
            else:
                await call.edit(final_text)
        else:
            await call.edit(
                f"❌ <b>Ошибка при обработке через Gemini</b>\n"
                f"Попробуй ещё раз или используй <code>.valbb</code>"
            )

        self._db.set(self.strings["name"], f"news_{news_id}", None)

    async def _inline_reject(self, call, news_id: str):
        """Обработка нажатия кнопки ❌"""
        self._db.set(self.strings["name"], f"news_{news_id}", None)
        await call.delete()

    # ═══════════════════════════════════
    #         GEMINI ОБРАБОТКА
    # ═══════════════════════════════════

    async def _process_with_gemini(self, text: str, media_urls: list) -> str:
        """Отправляет текст в Google Gemini и получает BB-код"""
        api_key = self.config["api_key"]
        model = self.config["gemini_model"]
        custom_prompt = self.config["custom_prompt"]

        examples = self._db.get(self.strings["name"], "examples", [])

        examples_block = ""
        if examples:
            max_ex = int(self.config["max_examples"])
            if len(examples) > max_ex:
                selected = list(examples[-max_ex:])
            else:
                selected = list(examples)

            joined_examples = "\n\n---\n\n".join(selected)
            max_examples_chars = 8000
            if len(joined_examples) > max_examples_chars:
                joined_examples = joined_examples[:max_examples_chars].rsplit("\n", 1)[0]

            examples_block = (
                "\n\n=== ПРИМЕРЫ ГОТОВЫХ ТЕМ С ФОРУМА ===\n"
                "Ниже приведены реальные темы с форума. "
                "Твоя задача — писать ТОЧНО в таком же стиле, "
                "с такой же структурой и BB-кодами.\n\n"
                + joined_examples
                + "\n\n=== КОНЕЦ ПРИМЕРОВ ===\n"
                "Строго повторяй стиль, структуру и оформление "
                "из примеров выше!\n"
            )

        media_block = ""
        if media_urls:
            media_block = (
                "\n\nВ посте есть медиафайлы — "
                "ОБЯЗАТЕЛЬНО вставь их в BB-код:\n"
            )
            for i, mu in enumerate(media_urls, 1):
                if mu["type"] == "photo":
                    media_block += (
                        f"{i}. [Изображение] {mu['url']} — "
                        f"вставь через [IMG]{mu['url']}[/IMG] или "
                        f"[IMG=align=center]{mu['url']}[/IMG]\n"
                    )
            media_block += (
                "Размести медиафайлы в подходящих местах поста. "
                "Не пропускай ни одного!\n"
            )

        prompt = (
            "Ты помощник для написания постов на игровом форуме "
            "про Valorant.\n\n"
            + (
                "ГЛАВНОЕ ПРАВИЛО: у тебя есть примеры реальных тем "
                "с этого форума. "
                "Пиши ТОЧНО в таком же стиле и с таким же оформлением "
                "BB-кодов как в примерах. "
                "Примеры — это эталон, которому нужно следовать.\n\n"
                if examples_block
                else ""
            )
            + "Задача:\n"
            "1. Перефразировать новость своими словами "
            "(не придумывай факты)\n"
            "2. Придумать заголовок темы\n"
            "3. Оформить в BB-код\n\n"
            "Требования:\n"
            "- Грамотный русский язык\n"
            "- Без игрового сленга\n"
            "- Без секции «Источник», без подписи автора\n"
            "- Только факты из оригинала\n"
            + examples_block
            + "\nДоступные BB-коды:\n"
            "[B]жирный[/B], [I]курсив[/I], [U]подчёркивание[/U]\n"
            "[COLOR=red]текст[/COLOR], [SIZE=5]текст[/SIZE]\n"
            "[URL=ссылка]текст[/URL]\n"
            "[IMG]url[/IMG], [IMG=align=center]url[/IMG], "
            "[IMG=align=left]url[/IMG]\n"
            "[LIST][*]пункт[/LIST], [CENTER]текст[/CENTER]\n"
            "[QUOTE]цитата[/QUOTE], [SPOILER=заголовок]текст[/SPOILER]\n"
            + media_block
            + (
                f"\n\nДополнительно: {custom_prompt}"
                if custom_prompt
                else ""
            )
            + "\n\nФОРМАТ ОТВЕТА:\n"
            "Первая строка — заголовок темы "
            "(без BB-кодов, без кавычек)\n"
            "Пустая строка\n"
            "Тело поста с BB-кодами\n\n"
            "Отвечай ТОЛЬКО готовым результатом, без пояснений.\n\n"
            f"Новость:\n\n{text}"
        )

        try:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={api_key}"
            )

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    json={
                        "contents": [
                            {"parts": [{"text": prompt}]}
                        ],
                        "generationConfig": {
                            "temperature": 0.6,
                            "maxOutputTokens": 4000,
                        },
                    },
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    if resp.status != 200:
                        error_text = await resp.text()
                        logger.error(
                            f"ValorantNews Gemini error: "
                            f"{resp.status} - {error_text}"
                        )
                        return None

                    data = await resp.json()

                    try:
                        return (
                            data["candidates"][0]["content"]
                            ["parts"][0]["text"]
                        )
                    except (KeyError, IndexError) as e:
                        logger.error(
                            f"ValorantNews: парсинг Gemini: {e}"
                        )
                        logger.error(f"ValorantNews: ответ: {data}")
                        return None

        except asyncio.TimeoutError:
            logger.error("ValorantNews: Gemini timeout (2 мин)")
            return None
        except Exception as e:
            logger.error(f"ValorantNews Gemini error: {e}")
            return None

    @staticmethod
    def _split_text(text: str, max_length: int = 4000) -> list:
        """Разбивает текст на части"""
        if len(text) <= max_length:
            return [text]

        chunks = []
        while text:
            if len(text) <= max_length:
                chunks.append(text)
                break

            split_pos = text.rfind("\n", 0, max_length)
            if split_pos == -1:
                split_pos = max_length

            chunks.append(text[:split_pos])
            text = text[split_pos:].lstrip("\n")

        return chunks

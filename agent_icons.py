"""Пары значков из act_codex_by_userbotgame и act_claude_by_userbotgame."""
import asyncio
import time
from contextvars import ContextVar

from aiogram.exceptions import (ClientDecodeError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)
from aiogram.types import MessageEntity

# Временные сбои. При ответе 502 Telegram может прислать HTML вместо JSON.
TRANSIENT = (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, ClientDecodeError)

# Тема личного чата, в которую уходят сообщения. None означает общий чат.
TOPIC = ContextVar("topic", default=None)
LOST = set()  # Темы, которых больше нет в Telegram.

# Обычный эмодзи, Codex, Claude. В обоих наборах первый значок служит логотипом.
ICONS = {
    "logo": ("✨", "5294009790362594584", "5294034486424547063"),
    "think": ("🤔", "5294415080656519700", "5294435082319212694"),
    "run": ("💻", "5291979121235114199", "5292264113790036206"),
    "done": ("✅", "5291780006551272984", "5294304562558057839"),
    "failed": ("😵", "5294478702007072040", "5294399953781700028"),
    "idle": ("😴", "5294363145911972493", "5294339618081124283"),
    "look": ("🧐", "5292163074684400858", "5292090360888087124"),
    "see": ("👀", "5294478040582110986", "5294204296546527308"),
    "tokens": ("🪙", "5293994908300914767", "5294528605232086947"),
    "agents": ("👥", "5294414307562401770", "5294233141546889875"),
    "read": ("📄", "5294218044736846159", "5294486042106178967"),
    "start": ("⚡", "5293998692167120201", "5294455487708835980"),
    "tool": ("🔌", "5294485896077294637", "5294441198352641172"),
    "wait": ("⏳", "5291982926576137641", "5294528699721364138"),
    "stop": ("🏁", "5294298605438415783", "5294047388506303742"),
    "reply": ("💬", "5294274905808875348", "5294104842283824933"),
    "write": ("🛠️", "5294500322872440938", "5294397548600013038"),
    "ask": ("❓", "5294163859429438108", "5294364400042422110"),
    "approve": ("🛡️", "5294056695700437632", "5294360508802055053"),
    "retry": ("🔄", "5291856809156497606", "5291805819304719487"),
    "web": ("🌐", "5294226218059626133", "5294074021598508546"),
    "plan": ("💡", "5294534089905321712", "5294430937675772573"),
}


def place():
    return {"message_thread_id": TOPIC.get()} if TOPIC.get() else {}


def icon_id(action, claude=False):
    return ICONS[action][2 if claude else 1]


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


def decorate(parts):
    text = ""
    entities = []
    for action, claude, body in parts:
        if action:
            emoji = ICONS[action][0]
            entities.append(MessageEntity(type="custom_emoji", offset=utf16(text), length=utf16(emoji),
                                          custom_emoji_id=icon_id(action, claude)))
            text += emoji + " "
        text += body
    return text, entities


async def post(method, chat, content, **options):
    """Отправляет новое сообщение в текущую тему."""
    try:
        return await method(chat, content, **options, **place())
    except TelegramBadRequest as exc:
        if not place() or not any(word in str(exc).lower() for word in ("thread not found", "topic")):
            raise
        LOST.add(TOPIC.get())
        TOPIC.set(None)  # Тему удалили. Ответ важнее места, отправляем в общий чат.
        return await method(chat, content, **options)


async def persist(publish, attempts=True):
    # Codex не повторит событие. Без новой попытки ответ или запрос доступа потеряется.
    deadline = time.monotonic() + 300
    while True:
        try:
            return await publish()
        except TRANSIENT as exc:
            if not attempts or time.monotonic() >= deadline:
                raise
            await asyncio.sleep(getattr(exc, "retry_after", 5))


async def send(bot, chat, parts, markup=None, edit=None, formatting=()):
    text, entities = decorate(parts)
    # Разметка ответа отсчитывается от начала последней части.
    shift = utf16(text) - utf16(parts[-1][2])
    formatting = [e.model_copy(update={"offset": e.offset + shift}) for e in formatting]
    entities += formatting
    async def publish():
        options = dict(entities=entities, reply_markup=markup, disable_web_page_preview=True)
        if edit is None:
            return await post(bot.send_message, chat, text, **options)
        return await bot.edit_message_text(text, chat_id=chat, message_id=edit, **options)
    async def retry():
        return await persist(publish, edit is None)
    try:
        return await retry()
    except TelegramBadRequest as exc:
        if not any(word in str(exc).lower() for word in ("emoji", "premium", "entity", "entities", "document_invalid")):
            raise
        entities = formatting or None
        if markup:
            rows = [[b.model_copy(update={"icon_custom_emoji_id": None}) for b in row]
                    for row in markup.inline_keyboard]
            markup = markup.model_copy(update={"inline_keyboard": rows})
        try:
            return await retry()
        except TelegramBadRequest:
            if not formatting:
                raise
            entities = None
            return await retry()

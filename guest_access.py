"""Личные задачи доверенных гостей. Владелец управляет доступом из своего чата."""
import asyncio
import json
import re
import secrets
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import telegram_bridge as tg
from agent_icons import TRANSIENT

OUTBOX = 20  # Больше неотправленных сообщений одному человеку не копим.
PROFILE = "telegram_guest"
SECRETS = ("**/.env*", "**/*.pem", "**/*.key")
LIMITS = (0, 5, 20, 50)
USAGE = """/access ID net on — разрешить командам сеть, off — запретить
/access ID write off — только чтение, on — разрешить запись в папку гостя
/access ID folder E:\\Code\\Demo — открыть папку проекта для чтения, повтор закроет её
/access ID limit 10 — задач в день, 0 снимет ограничение"""


@dataclass
class Rights:
    net: bool = False
    write: bool = True
    limit: int = 0
    folders: list[str] = field(default_factory=list)
    used: int = 0
    day: str = ""

    @classmethod
    def load(cls, data):
        rights = cls(**data)
        if (type(rights.net) is not bool or type(rights.write) is not bool or type(rights.day) is not str
                or any(type(n) is not int or n < 0 for n in (rights.limit, rights.used))
                or type(rights.folders) is not list or not all(type(p) is str for p in rights.folders)):
            raise ValueError()
        return rights

    def left(self):
        used = self.used if self.day == date.today().isoformat() else 0
        return max(0, self.limit - used) if self.limit else None

    def spend(self):
        today = date.today().isoformat()
        self.used, self.day = (self.used if self.day == today else 0) + 1, today


@dataclass
class Dialog:
    thread: str
    turn: str | None = None
    answered: bool = False


class Guests:
    def __init__(self, main):
        self.owner, self.bot, self.rpc = main.owner, main.bot, main.codex
        self.dialogs: dict[int, Dialog] = {}
        self.outbox: dict[int, list[str]] = {}
        self.senders: dict[int, asyncio.Task] = {}
        self.path = tg.STATE / f"guests-{int(self.bot.id)}-{self.owner}.json"
        try:
            data = json.loads(self.path.read_bytes())
            if isinstance(data, list):  # До появления прав файл хранил только номера.
                if not all(type(uid) is int for uid in data):
                    raise ValueError()
                data = {uid: {} for uid in data}
            self.allowed = {int(uid): Rights.load(rights) for uid, rights in data.items()}
            if any(uid <= 0 for uid in self.allowed):
                raise ValueError()
            self.allowed.pop(self.owner, None)
        except FileNotFoundError:
            self.allowed = {}
        except (ValueError, TypeError, AttributeError, OSError):
            self.allowed = None
        self.isolated = None  # Станет известно при первой задаче гостя.

    def save(self, updated):
        try:
            stage = self.path.with_suffix("." + secrets.token_hex(6) + ".tmp")
            with stage.open("x", encoding="utf-8") as f:
                json.dump({uid: asdict(updated[uid]) for uid in sorted(updated)}, f, ensure_ascii=False)
            stage.replace(self.path)
        except OSError:
            return False
        self.allowed = updated
        return True

    def busy(self, uid):
        return uid in self.dialogs and self.dialogs[uid].turn

    def card(self, uid):
        rights = self.allowed[uid]
        reading = "только своя папка"
        if self.isolated is False:
            reading = "другие файлы на ПК тоже. Режим mxc в этой Windows или версии Codex недоступен"
        elif rights.folders:
            reading += " и " + ", ".join(rights.folders)
        left = rights.left()
        lines = [f"Гость {uid} · " + ("работает" if self.busy(uid) else "свободен"),
                 "Сеть для команд · " + ("разрешена" if rights.net else "запрещена"),
                 "Запись · " + ("в своей папке" if rights.write else "запрещена"),
                 "Чтение · " + reading,
                 "Задачи · " + ("без ограничения" if left is None else f"{rights.limit} в день, осталось {left}"),
                 "", USAGE.replace("ID", str(uid)), "",
                 "После изменения прав диалог гостя начнётся заново. Лимит на диалог не влияет."]
        def button(text, value):
            return InlineKeyboardButton(text=text, callback_data=f"guest:{uid}:{value}")
        following = LIMITS[(LIMITS.index(rights.limit) + 1) % len(LIMITS)] if rights.limit in LIMITS else 0
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
            [button("Запретить сеть" if rights.net else "Разрешить сеть", "net-off" if rights.net else "net-on"),
             button("Запретить запись" if rights.write else "Разрешить запись", "write-off" if rights.write else "write-on")],
            [button(f"Лимит {following} в день" if following else "Снять лимит", f"limit-{following}")]])

    async def manage(self, command, arg):
        """Возвращает текст и кнопки для владельца."""
        if command == "/id":
            return f"Твой Telegram ID {self.owner}.", None
        if self.allowed is None:
            return "Не удалось прочитать список гостей. Доступ закрыт. Проверь файл guests на ПК.", None
        if command == "/access" and not arg:
            lines = [f"{uid} · " + ("работает" if self.busy(uid) else "свободен") for uid in sorted(self.allowed)]
            rows = [[InlineKeyboardButton(text=f"Права {uid}", callback_data=f"guest:{uid}:show")]
                    for uid in sorted(self.allowed)[:50]]
            return "\n".join(lines or ["Гостей пока нет."]) + (
                "\nПопроси друга написать боту /id. Выдать доступ можно командой /grant ID, "
                "отозвать через /revoke ID. Права гостя покажет /access ID. "
                "Гостевые задачи запускаются сразу на твоём ПК. Давай доступ только тем, кому доверяешь."), (
                InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        number, _, change = arg.partition(" ") if command == "/access" else (arg, "", "")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", number) or int(number) >= 2**52 or int(number) == self.owner:
            return f"Напиши {command} и числовой Telegram ID друга. Его покажет команда /id.", None
        uid = int(number)
        if command == "/access":
            if uid not in self.allowed:
                return f"У {uid} нет доступа. Выдать его можно командой /grant {uid}.", None
            problem = await self.change(uid, change.strip()) if change.strip() else ""
            text, markup = self.card(uid)
            return (problem + "\n\n" if problem else "") + text, markup
        grant = command == "/grant"
        if grant == (uid in self.allowed):
            return (f"У {uid} уже есть доступ." if grant else f"У {uid} нет доступа."), None
        updated = {key: value for key, value in self.allowed.items() if key != uid}
        if grant:
            updated[uid] = Rights()
        if not self.save(updated):
            return "Не удалось сохранить список гостей. Доступ остался прежним.", None
        if grant:
            text, markup = self.card(uid)
            return (f"Доступ для {uid} открыт. Друг может написать задачу боту в личку. "
                    f"Отозвать доступ /revoke {uid}.\n\n{text}"), markup
        self.mute(uid)
        stopped = await self.disconnect(uid)
        return f"Доступ для {uid} закрыт." + ("" if stopped else " Проверь на ПК, остановилась ли задача."), None

    async def change(self, uid, text):
        name, _, value = text.partition(" ")
        value = value.strip().strip('"')
        rights = replace(self.allowed[uid])
        if name in ("net", "write") and value in ("on", "off"):
            setattr(rights, name, value == "on")
        elif name == "limit" and re.fullmatch("[0-9]{1,4}", value):
            rights.limit = int(value)
        elif name == "folder" and value:
            path = Path(value)
            if value in rights.folders:
                rights.folders = [p for p in rights.folders if p != value]
            else:
                path = path.resolve() if path.is_absolute() else None
                if not path or not path.is_dir() or path == path.parent or not tg.allowed_folder(path):
                    return "Папка не открыта. Укажи полный путь к папке проекта, с которой бот уже работает."
                rights.folders = ([p for p in rights.folders if p != str(path)] if str(path) in rights.folders
                                  else [*rights.folders, str(path)])
                if len(rights.folders) > 10:
                    return "Можно открыть не больше десяти папок."
        else:
            return "Не понял настройку. Примеры ниже."
        if rights == self.allowed[uid]:
            return ""
        if not self.save({**self.allowed, uid: rights}):
            return "Не удалось сохранить права. Они остались прежними."
        if name != "limit" and not await self.disconnect(uid):
            return "Права сохранены. Проверь на ПК, остановилась ли текущая задача гостя."
        return ""

    def mute(self, uid):
        self.outbox.pop(uid, None)
        if sender := self.senders.pop(uid, None):
            sender.cancel()

    async def disconnect(self, uid):
        dialog = self.dialogs.pop(uid, None)
        if not dialog:
            return True
        try:
            async with asyncio.timeout(5):
                if dialog.turn:
                    await self.rpc.call("turn/interrupt", {"threadId": dialog.thread, "turnId": dialog.turn})
                await self.rpc.call("thread/unsubscribe", {"threadId": dialog.thread})
        except (OSError, RuntimeError, TimeoutError):
            return False
        return True

    async def close(self):
        senders = list(self.senders.values())
        if senders:
            await asyncio.wait(senders, timeout=5)
        for uid in list(self.senders):
            self.mute(uid)
        await asyncio.gather(*(self.disconnect(uid) for uid in list(self.dialogs)))
        await asyncio.gather(*senders, return_exceptions=True)

    async def say(self, uid, text):
        # Отправка идёт отдельно. Лимит Telegram в чате гостя не должен задерживать владельца и других гостей.
        box = self.outbox.setdefault(uid, [])
        if len(box) < OUTBOX:
            box.append(text)
        if uid not in self.senders:
            self.senders[uid] = asyncio.create_task(self.send(uid))

    async def send(self, uid):
        try:
            while box := self.outbox.get(uid):
                try:
                    await tg.deliver(self.bot, uid, box.pop(0), claude=False)
                except (*TRANSIENT, TelegramAPIError, TimeoutError):
                    # Блокировка бота гостем не должна оборвать работу владельца.
                    pass
        finally:
            if self.senders.get(uid) is asyncio.current_task():
                del self.senders[uid]
                self.outbox.pop(uid, None)

    async def start(self, uid, cwd):
        rights = self.allowed[uid]
        config = (await self.rpc.call("config/read", {"cwd": str(cwd)}))["config"]
        servers = set(config.get("mcp_servers") or {}) | {"telegram"}
        options = {f"mcp_servers.{name}.enabled": False for name in servers}
        for feature in ("apps", "plugins", "computer_use", "browser_use", "memories", "multi_agent"):
            options[f"features.{feature}"] = False
        # Папки, которые бот перестал считать разрешёнными, гостю тоже не открываем.
        folders = [p for p in rights.folders if Path(p).is_dir() and tg.allowed_folder(p)]
        access = "Работай только в своей рабочей папке."
        if folders:
            access += " Для чтения открыты также " + ", ".join(folders) + "."
        params = {
            "cwd": str(cwd), "approvalPolicy": "never", "ephemeral": True,
            "developerInstructions": f"Это задача гостя Telegram. Отвечай по-русски. {access} "
            "Не обращайся к другим проектам, личным файлам, секретам, настройкам, "
            "другим агентам или чатам. Не меняй права. Гость получит итоговый текст автоматически.",
        }
        if self.isolated is not False:
            # Песочница mxc закрывает чтение всего, что не перечислено в профиле.
            files = {":minimal": "read", ":workspace_roots": {".": "write" if rights.write else "read"}}
            files.update({p: {".": "read", **dict.fromkeys(SECRETS, "deny")} for p in folders})
            profile = {"windows.sandbox": "mxc", "default_permissions": PROFILE,
                       f"permissions.{PROFILE}.filesystem": files, f"permissions.{PROFILE}.network.enabled": rights.net}
            try:
                result = await self.rpc.call("thread/start", {**params, "config": {**options, **profile}})
            except RuntimeError:
                if self.isolated:  # Изоляция работала. Из-за разового сбоя права гостя не расширяем.
                    raise
            else:
                if (result.get("activePermissionProfile") or {}).get("id") == PROFILE:
                    self.isolated = True
                    return self.checked(result, cwd, rights)
                await self.rpc.call("thread/unsubscribe", {"threadId": result["thread"]["id"]})
                if self.isolated:
                    raise RuntimeError("Изоляция гостя не включилась")
        options.update({"sandbox_workspace_write.network_access": rights.net,
                        "sandbox_workspace_write.writable_roots": [],
                        "sandbox_workspace_write.exclude_tmpdir_env_var": True,
                        "sandbox_workspace_write.exclude_slash_tmp": True})
        result = await self.rpc.call("thread/start", {
            **params, "sandbox": "workspace-write" if rights.write else "read-only", "config": options})
        dialog = self.checked(result, cwd, rights)
        if self.isolated is None:
            await tg.deliver(self.bot, self.owner, f"Задача гостя {uid} запущена без изоляции чтения. Режим mxc в этой "
                             "Windows или версии Codex недоступен, поэтому гость может прочитать другие файлы на ПК. "
                             f"Закрыть доступ можно командой /revoke {uid}.", claude=False)
        self.isolated = False
        return dialog

    def checked(self, result, cwd, rights):
        policy = result["sandbox"]
        thread = result["thread"]["id"]
        if (not thread or thread in (self.rpc.thread, self.rpc.cli)
                or any(d.thread == thread for d in self.dialogs.values())
                or result["approvalPolicy"] != "never" or Path(result["cwd"]).resolve() != cwd
                or policy["type"] not in (("workspaceWrite", "readOnly") if rights.write else ("readOnly",))
                or (policy.get("networkAccess") and not rights.net)
                or any(Path(p).resolve() != cwd for p in policy.get("writableRoots", []))):
            raise RuntimeError("Неподходящий режим гостя")
        return Dialog(thread)

    async def message(self, msg):
        if tg.forwarded(msg):
            return
        uid, text = msg.chat.id, tg.written(msg).strip()
        if text == "/id" or (text == "/start" and uid not in (self.allowed or ())):
            return await self.say(uid, f"Твой Telegram ID {uid}. Передай его владельцу бота для доступа.")
        if uid not in (self.allowed or ()):
            return
        dialog = self.dialogs.get(uid)
        busy = dialog and dialog.turn
        left = self.allowed[uid].left()
        if text == "/status":
            limit = "" if left is None else f" Осталось задач на сегодня: {left}."
            return await self.say(uid, ("Выполняю твою задачу." if busy else "Можешь прислать задачу.") + limit)
        if text == "/stop" and not busy:
            return await self.say(uid, "Сейчас нет активной задачи.")
        if not text or tg.attached(msg) or (text.startswith("/") and text != "/stop"):
            return await self.say(uid, "Пришли задачу текстом. /status покажет её состояние, /stop прервёт работу. "
                                  "Задачи выполняются на компьютере владельца. Не присылай секреты.")
        try:
            if text == "/stop":
                await self.rpc.call("turn/interrupt", {"threadId": dialog.thread, "turnId": dialog.turn})
                return
            if busy:
                return await self.say(uid, "Дождись ответа или отправь /stop.")
            if left == 0:
                return await self.say(uid, "Лимит задач на сегодня закончился. Попробуй завтра или попроси владельца его поднять.")
            cwd = tg.DESKTOP.resolve() / "CodexGuests" / str(uid)
            if cwd.resolve() != cwd:
                raise ValueError()
            cwd.mkdir(parents=True, exist_ok=True)
            if cwd.resolve() != cwd:
                raise ValueError()
            if not dialog:
                dialog = self.dialogs[uid] = await self.start(uid, cwd)
            result = await self.rpc.call("turn/start", {"threadId": dialog.thread,
                                          "input": [{"type": "text", "text": text}]})
            dialog.turn, dialog.answered = result["turn"]["id"], False
            if left is not None:
                self.allowed[uid].spend()
                self.save(self.allowed)
            await self.say(uid, "Принял задачу. Ответ пришлю сюда.")
        except (RuntimeError, ValueError, OSError, KeyError, TimeoutError):
            await self.say(uid, "Не удалось выполнить команду. Попроси владельца проверить Codex на ПК.")

    async def event(self, data):
        p = data.get("params") or {}
        for uid, dialog in self.dialogs.items():
            if p.get("threadId") != dialog.thread:
                continue
            method = data["method"]
            if "id" in data:
                reply = {"error": {"code": -32601, "message": "Unsupported guest request"}}
                if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                    reply = {"result": {"decision": "decline"}}
                elif method == "item/permissions/requestApproval":
                    reply = {"result": {"permissions": {}, "scope": "turn"}}
                self.rpc.write({"id": data["id"], **reply})
            elif dialog.turn and method == "item/completed" and p.get("turnId") == dialog.turn:
                item = p["item"]
                if item["type"] == "agentMessage" and item.get("phase") == "final_answer" and item.get("text"):
                    dialog.answered = True
                    await self.say(uid, item["text"])
            elif dialog.turn and method == "turn/completed" and p["turn"]["id"] == dialog.turn:
                dialog.turn = None
                status = p["turn"]["status"]
                if not dialog.answered:
                    await self.say(uid, {"interrupted": "Задача остановлена.", "completed": "Задача завершена."}
                                   .get(status, "Codex не закончил задачу."))
            return True
        return False

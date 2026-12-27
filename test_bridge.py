import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiohttp import ClientError

import agent_icons
import install
import telegram_bridge as tg


def msg(text, user=7, chat=7, kind="private"):
    return Obj(callback_query=None, message=Obj(from_user=Obj(id=user, is_bot=False), chat=Obj(id=chat, type=kind),
               message_id=15, text=text, caption=None, photo=None, document=None, audio=None, video=None, voice=None))


def click(key, user=7, mid=15):
    update = msg(None, user)
    update.message.message_id = mid
    return Obj(callback_query=Obj(id="callback", data=key, message=update.message, from_user=update.message.from_user))


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.send_message.return_value = Obj(message_id=15)
        self.server = Obj(thread="tid", first_pending=False, connect=AsyncMock(return_value=None),
                          call=AsyncMock(return_value={"turn": {"id": "turn1"}}), write=Mock())
        self.chat = tg.Chat(self.bot, 7, self.server)

    def test_installer_preserves_settings_and_can_run_twice(self):
        bridge = Path("telegram_bridge.py")
        for flag in ("", "mcp_lazy_stdio_startup = true  # keep\r\n"):
            src = ("[features]\r\n" + flag + "hooks = true\r\n"
                   "[mcp_servers.telegram]\r\nargs = ['telegram_bridge.py','--mcp']\r\n").encode()
            result = install.startup_config(src, bridge)
            self.assertIn(b"mcp_lazy_stdio_startup = false", result)
            self.assertIn(b"hooks = true\r\n", result)
            if flag:
                self.assertIn(b"# keep", result)
            self.assertEqual(install.startup_config(result, bridge), result)
            with self.assertRaises(ValueError):
                install.startup_config(src, Path("other.py"))

    async def test_telegram_dns_fallback(self):
        response = AsyncMock()
        response.raise_for_status = Mock()
        response.json.return_value = {"Answer": [{"type": 1, "data": "127.0.0.1"}, {"type": 1, "data": "149.154.166.110"}]}
        with (patch("aiohttp.resolver.ThreadedResolver.resolve", side_effect=TimeoutError),
              patch("aiohttp.ClientSession.get") as get):
            get.return_value.__aenter__.return_value = response
            resolver = tg.TelegramResolver()
            result = await resolver.resolve("api.telegram.org", 443)
            self.assertEqual(result[0]["hostname"], "api.telegram.org")
            self.assertEqual(result[0]["host"], "149.154.166.110")
            self.assertEqual(result[0]["port"], 443)
            with self.assertRaises(TimeoutError):
                await resolver.resolve("example.org", 443)
            get.assert_called_once()

    async def test_telegram_dns_normal(self):
        with (patch("aiohttp.resolver.ThreadedResolver.resolve", return_value=["local"]),
              patch("aiohttp.ClientSession.get") as get):
            self.assertEqual(await tg.TelegramResolver().resolve("api.telegram.org", 443), ["local"])
            get.assert_not_called()

    async def test_proxy_file(self):
        state = Path(tempfile.mkdtemp())
        with patch.object(tg, "STATE", state):
            self.assertIsNone(tg.proxy())
            for text, result in (("", None), ("# socks5://a:1\n\n", None), ("socks5://u:p@host:1080\n", "socks5://u:p@host:1080"),
                                 ("\ufeffhttp://127.0.0.1:8080", "http://127.0.0.1:8080")):
                (state / "proxy.txt").write_text(text, "utf-8")
                self.assertEqual(tg.proxy(), result)
            for text in ("host:1080", "socks5://host", "ftp://secret:1", "http://a:1\nhttp://b:2", "socks5://secret:port"):
                (state / "proxy.txt").write_text(text, "utf-8")
                with self.assertRaises(tg.ProxyError) as error:
                    tg.telegram("123456:" + "a" * 30)
                self.assertNotIn("secret", str(error.exception))

    async def test_requests_go_through_proxy_and_its_failure_is_a_network_error(self):
        hosts = []
        async def socks(reader, writer):
            await reader.readexactly(3)
            writer.write(b"\x05\x00")
            await reader.readexactly(4)
            hosts.append(await reader.readexactly((await reader.readexactly(1))[0]))
            writer.write(b"\x05\x05\x00\x01" + bytes(6))  # Соединение отклонено.
            await writer.drain()
            writer.close()
        state = Path(tempfile.mkdtemp())
        server = await asyncio.start_server(socks, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        (state / "proxy.txt").write_text(f"socks5://127.0.0.1:{port}", "utf-8")
        with patch.object(tg, "STATE", state):
            async with server, tg.telegram("123456:" + "a" * 30).context() as bot:
                with self.assertRaises(TelegramNetworkError):
                    await bot.get_me(request_timeout=5)
                with self.assertRaises(ClientError):
                    await bot.download_file("photo.jpg", timeout=5)
        self.assertEqual(hosts, [b"api.telegram.org"] * 2)

    async def test_not_owner_or_group(self):
        forwarded = msg("/codex", 11)
        forwarded.message.forward_origin = Obj()
        robot = msg("/start")
        robot.message.from_user.is_bot = True
        for update in (msg("/codex", 11), msg("/codex", 7, 11), msg("/codex", kind="group"), forwarded, robot):
            await self.chat.update(update)
        self.assertFalse(self.chat.active)
        self.bot.send_message.assert_not_called()

    async def test_owner_forwards_are_quotes_even_when_they_look_like_commands(self):
        await self.chat.attach()
        for command in ("/off", "/new", "/stop", "/status", "Ответь клиенту"):
            update = msg(command)
            update.message.forward_origin = Obj()
            self.assertTrue(await self.chat.update(update))
            method, params = self.server.call.await_args.args
            self.assertEqual(method, "turn/start" if command == "/off" else "turn/steer")
            text = params["input"][0]["text"]
            self.assertIn("Переслан", text)
            self.assertIn(command, text)
            self.assertFalse(text.startswith("/"))

    async def test_forwarded_photo_and_caption(self):
        await self.chat.attach()
        update = msg(None)
        update.message.forward_origin = Obj()
        update.message.photo = [Obj(file_size=2000)]
        update.message.caption = "Текст под фото"
        with patch.object(Path, "mkdir"):
            await self.chat.update(update)
        inputs = self.server.call.await_args.args[1]["input"]
        self.assertIn("Переслан", inputs[0]["text"])
        self.assertIn(update.message.caption, inputs[0]["text"])
        self.assertEqual(inputs[1]["type"], "localImage")

    async def test_forward_is_never_an_answer_or_approval(self):
        await self.chat.attach()
        update = msg("Да")
        update.message.forward_origin = Obj()
        self.chat.question = (4, [{"id": "q"}], {})
        await self.chat.update(update)
        self.assertIsNotNone(self.chat.question)
        self.chat.question = None
        self.chat.buttons["pending"] = (8, 15, time.monotonic() + 10)
        await self.chat.update(update)
        forwarded_click = click("yes:pending")
        forwarded_click.callback_query.message.forward_origin = Obj()
        await self.chat.update(forwarded_click)
        self.server.write.assert_not_called()
        self.server.call.assert_not_called()
        self.assertIn("pending", self.chat.buttons)

    async def test_task_and_followup(self):
        await self.chat.update(msg("hello"))
        self.server.call.assert_not_called()
        await self.chat.update(msg("/codex"))
        await self.chat.update(msg("new task"))
        await self.chat.update(msg("extra"))
        await self.chat.update(msg("/stop"))
        self.assertEqual([a.args[0] for a in self.server.call.call_args_list], ["turn/start", "turn/steer", "turn/interrupt"])
        await self.chat.event({"method": "turn/completed", "params": {"threadId": "tid", "turn": {"id": "turn1", "status": "interrupted"}}})
        self.assertIsNone(self.chat.turn)
        self.assertFalse(await self.chat.update(msg("/off")))

    async def test_confirm(self):
        self.chat.active = True
        self.chat.turn = "one"
        await self.chat.event({"id": 18, "method": "item/commandExecution/requestApproval",
                               "params": {"threadId": "tid", "turnId": "one", "command": "python -V"}})
        key = "yes:" + next(iter(self.chat.buttons))
        await self.chat.update(click(key, user=8))
        await self.chat.update(click(key, mid=16))
        self.server.write.assert_not_called()
        await self.chat.update(click(key))
        await self.chat.update(click(key))
        self.server.write.assert_called_once_with({"id": 18, "result": {"decision": "accept"}})

    async def test_stale(self):
        self.chat.buttons["old"] = (5, 15, time.monotonic() - 3)
        await self.chat.update(click("yes:old"))
        self.server.write.assert_not_called()

    async def test_private_or_hidden_command_declined(self):
        self.chat.active = True
        self.chat.turn = "t"
        for command in [None, "echo API_KEY=hidden", "X" * 4000]:
            await self.chat.event({"id": 10, "method": "item/commandExecution/requestApproval",
                                   "params": {"threadId": "tid", "turnId": "t", "command": command}})
            self.server.write.assert_called_with({"id": 10, "result": {"decision": "decline"}})
        self.assertFalse(self.chat.buttons)

    async def test_question_and_output(self):
        self.chat.turn, self.chat.active = "turn1", True
        await self.chat.event({"id": 4, "method": "item/tool/requestUserInput", "params":
                               {"threadId": "tid", "questions": [{"id": "q", "question": "Где?"}]}})
        await self.chat.update(msg("Здесь"))
        self.server.write.assert_called_once_with({"id": 4, "result": {"answers": {"q": {"answers": ["Здесь"]}}}})
        await self.chat.event({"method": "item/completed", "params": {"threadId": "tid", "turnId": "turn1",
                               "item": {"type": "agentMessage", "text": "Результат"}}})
        self.assertEqual(self.bot.send_message.await_args.args, (7, "Результат"))

    async def test_live_cli_and_followup(self):
        self.server.connect.return_value = "already-running"
        await self.chat.attach()
        self.assertEqual(self.chat.turn, "already-running")
        await self.chat.update(msg("Уточняю из Telegram"))
        self.server.call.assert_awaited_once_with("turn/steer", {"threadId": "tid", "expectedTurnId": "already-running",
                                                              "input": [{"type": "text", "text": "Уточняю из Telegram"}]})
        for thread, turn in [("different", "already-running"), ("tid", "old"), (None, "already-running")]:
            await self.chat.event({"method": "item/completed", "params": {"threadId": thread, "turnId": turn,
                                   "item": {"type": "agentMessage", "text": "Чужой ответ"}}})
        self.bot.send_message.assert_not_called()
        await self.chat.event({"method": "turn/completed", "params": {"threadId": "tid",
                               "turn": {"id": "already-running", "status": "completed"}}})
        self.bot.reset_mock()
        await self.chat.event({"method": "turn/started", "params": {"threadId": "tid", "turn": {"id": "from-cli"}}})
        for phase in ("commentary", "final_answer"):
            await self.chat.event({"method": "item/completed", "params": {"threadId": "tid", "turnId": "from-cli",
                                   "item": {"type": "agentMessage", "phase": phase, "text": phase}}})
        await self.chat.event({"method": "turn/completed", "params": {"threadId": "tid",
                               "turn": {"id": "from-cli", "status": "completed"}}})
        self.assertEqual([x.args[1] for x in self.bot.send_message.await_args_list], ["commentary", "final_answer"])
        self.assertIsNone(self.chat.turn)

    async def test_mcp_starts_and_stops_listener(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def listen():
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        lines = [b'{"method":"notifications/initialized"}\n'] * 2
        def readline():
            if lines:
                return lines.pop()
            # Конец ввода приходит после запуска приёмника, как при закрытии Codex.
            while not started.is_set():
                time.sleep(.01)
            return b""
        with patch.object(sys, "stdin", Obj(buffer=Obj(readline=readline))), patch.object(tg, "run", side_effect=listen) as run:
            await tg.mcp()
        run.assert_awaited_once()
        self.assertTrue(started.is_set() and stopped.is_set())

    async def test_only_one_live_desktop_cli(self):
        c = tg.Codex()
        threads = {"bot": {"originator": "codex_telegram"}, "agent": {"parentThreadId": "parent"},
                   "elsewhere": {"cwd": str(tg.DESKTOP.parent)}, "temporary": {"ephemeral": True}}

        async def rpc(method, params):
            if method == "thread/loaded/list":
                return {"data": list(threads)}
            self.assertEqual(method, "thread/read")
            return {"thread": {"originator": "codex-tui", "cwd": str(tg.DESKTOP), **threads[params["threadId"]]}}

        c.call = rpc
        with patch.object(tg, "cli_windows", return_value=[(1, tg.DESKTOP.resolve())]):
            self.assertIsNone(await c.current_cli())
            threads["first"] = {}
            self.assertEqual(await c.current_cli(), "first")
            threads.pop("first")
            threads["second"] = {"cwd": str(tg.DESKTOP / "Demo")}
            self.assertEqual(await c.current_cli(), "second")

    async def test_closed_window_and_old_dialog_are_not_open(self):
        def thread(tid, folder, used):
            return {"id": tid, "cwd": str(tg.DESKTOP / folder), "createdAt": 1, "recencyAt": used}
        def opened(folders, *threads):
            windows = [(pid, folder and (tg.DESKTOP / folder).resolve()) for pid, folder in enumerate(folders)]
            return [t["id"] for t in tg.open_threads(windows, threads)]
        a, a_old, b = thread("a", "A", 9), thread("a_old", "A", 5), thread("b", "B", 7)
        self.assertEqual(opened(["A"], a_old, a, b), ["a"])
        self.assertEqual(opened(["B", "A"], a_old, a, b), ["b", "a"])
        self.assertEqual(opened(["A", "A"], a_old, a), ["a", "a_old"])
        self.assertEqual(opened(["C"], a), ["a"])
        self.assertEqual(opened([None], a, b), [])
        self.assertEqual(opened([], a), [])

    async def test_main_window_stays_when_another_opens(self):
        c = tg.Codex()
        c.cli = "main"
        c.call = AsyncMock(side_effect=lambda method, params: {"data": ["new", "main"]} if method == "thread/loaded/list" else
                           {"thread": {"originator": "codex-tui", "cwd": str(tg.DESKTOP), "createdAt": len(params["threadId"])}})
        windows = [(1, tg.DESKTOP.resolve()), (2, tg.DESKTOP.resolve())]
        with patch.object(tg, "cli_windows", return_value=windows):
            self.assertEqual(await c.current_cli(), "main")
        self.assertEqual(set(c.windows), {"main", "new"})

    async def test_first_telegram_task_starts_in_empty_cli_and_subscribes(self):
        c = tg.Codex()
        c.current_cli = AsyncMock(return_value="cli-id")
        c.call = AsyncMock(side_effect=[
            tg.WaitForCli(),
            {"thread": {"id": "cli-id", "originator": "codex-tui", "cwd": str(tg.DESKTOP),
                        "preview": "", "status": {"type": "idle"}, "canAcceptDirectInput": True}},
            {"config": {"sandbox_mode": "workspace-write"}},
            {"turn": {"id": "first"}},
            {"thread": {"id": "cli-id"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)},
            {"data": [{"status": "inProgress", "id": "first"}]},
        ])
        chat = tg.Chat(self.bot, 7, c)
        await chat.attach()
        self.assertTrue(c.first_pending)
        await chat.update(msg("/status"))
        self.bot.send_message.assert_awaited_once()
        await chat.update(msg("Проверь тесты"))
        self.assertFalse(c.first_pending)
        self.assertEqual((c.cli, c.thread, chat.turn), ("cli-id", "cli-id", "first"))
        calls = [x.args for x in c.call.await_args_list]
        self.assertEqual(calls[3], ("turn/start", {"threadId": "cli-id",
                                                 "input": [{"type": "text", "text": "Проверь тесты"}]}))
        self.assertEqual(calls[4][0], "thread/resume")
        self.assertNotIn("thread/start", [method for method, _ in calls])

    async def test_missing_history_alone_does_not_authorize_first_task(self):
        for extra in ({"preview": "existing"}, {"canAcceptDirectInput": False}, {"originator": "other"},
                      {"parentThreadId": "parent"}, {"cwd": str(tg.DESKTOP.parent)}, {}):
            c = tg.Codex()
            c.current_cli = AsyncMock(return_value="tid")
            c.call = AsyncMock(side_effect=[tg.WaitForCli(),
                {"thread": {"id": "tid", "originator": "codex-tui", "cwd": str(tg.DESKTOP),
                            "preview": "", "status": {"type": "idle"}, "canAcceptDirectInput": True, **extra}},
                {"config": {"sandbox_mode": "danger-full-access"}}])
            with self.assertRaises((tg.WaitForCli, RuntimeError)):
                await c.connect()
            self.assertIsNone(c.thread)

    def test_cli_process(self):
        processes = [Obj(pid=1, info={"name": "codex.exe"}, cmdline=lambda: ["codex.exe", "app-server", "proxy"])]
        with patch("psutil.process_iter", return_value=processes):
            self.assertIsNone(tg.cli_pid())
            def window(pid, created, *args):
                return Obj(pid=pid, info={"name": "codex.exe"}, cmdline=lambda: ["codex.exe", *args],
                           create_time=lambda: created, cwd=lambda: str(tg.DESKTOP))
            processes.append(window(2, 200))
            self.assertEqual(tg.cli_pid(), 2)
            processes.append(window(3, 100, "-C", "Demo"))
            root = tg.DESKTOP.resolve()
            self.assertEqual(tg.cli_windows(), [(3, root / "Demo"), (2, root)])
            self.assertEqual(tg.cli_pid(), 3)
            processes.append(window(4, 300, "--yolo"))
            self.assertIsNone(tg.cli_pid())

    def test_cli_full_access_or_hidden_project_is_ignored(self):
        proc = Obj(pid=2, info={"name": "codex.exe"}, cmdline=lambda: ["codex.exe", "--yolo"])
        with patch("psutil.process_iter", return_value=[proc]):
            self.assertIsNone(tg.cli_pid())
        self.assertFalse(tg.allowed_folder(tg.DESKTOP / ".codex"))
        self.assertFalse(tg.allowed_folder(tg.DESKTOP.parent))

    async def test_folders_outside_desktop(self):
        state, code = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()).resolve()
        project = code / "Проект"
        (project / ".hidden").mkdir(parents=True)
        (project / "report.txt").write_text("текст", "utf-8")
        with patch.object(tg, "STATE", state):
            self.assertFalse(tg.allowed_folder(project))
            (state / "folders.txt").write_text(f'# {tg.DESKTOP.parent}\nCode\n\n"{code}"\n', "utf-8-sig")
            self.assertTrue(tg.allowed_folder(project))
            self.assertTrue(tg.allowed_folder(tg.DESKTOP))
            for path in (project / ".hidden", code.parent, tg.DESKTOP.parent, str(code) + "-other"):
                self.assertFalse(tg.allowed_folder(path))
            self.assertTrue(tg.cli_thread({"originator": "codex-tui", "cwd": str(project)}))
            self.assertEqual(tg.attachment(str(project / "report.txt")), project / "report.txt")
            with self.assertRaises(ValueError):
                tg.attachment(str(state / "folders.txt"))

    async def test_folder_of_open_codex_window_is_added_once(self):
        home, code = Path(tempfile.mkdtemp()).resolve(), Path(tempfile.mkdtemp()).resolve()
        state, project = home / ".codex/telegram", code / "Проект"
        state.mkdir(parents=True)
        (project / ".hidden").mkdir(parents=True)
        file = state / "folders.txt"
        file.write_text(f"# {project}", "utf-8")
        def window(cwd, originator="codex-tui"):
            return tg.cli_thread({"originator": originator, "cwd": str(cwd)})
        with patch.object(tg, "STATE", state):
            self.assertFalse(window(project, "telegram"))
            for cwd in (home, home.anchor, state, project / ".hidden", code / "missing"):
                self.assertFalse(window(cwd))
            self.assertEqual(file.read_text("utf-8"), f"# {project}")
            self.assertTrue(window(project))
            self.assertTrue(window(project))
            self.assertEqual(file.read_text("utf-8"), f"# {project}\n{project}\n")
            self.assertTrue(tg.allowed_folder(project))
            self.assertFalse(tg.allowed_folder(code))
            file.write_text(str(code), "utf-16")
            before = file.read_bytes()
            self.assertFalse(window(project))
            self.assertEqual(file.read_bytes(), before)
            file.unlink()
            self.assertTrue(window(project))

    async def test_whole_disk_is_not_remembered(self):
        state = Path(tempfile.mkdtemp()).resolve()
        # Диск без настроек бота внутри, например E:\\.
        with patch.object(tg, "STATE", state), patch.object(Path, "samefile", return_value=False):
            self.assertFalse(tg.open_folder(state.anchor))
        self.assertFalse((state / "folders.txt").exists())

    async def test_folder_with_bot_settings_is_never_allowed(self):
        home = Path(tempfile.mkdtemp()).resolve()
        state = home / ".codex/telegram"
        (state / "inbox").mkdir(parents=True)
        (home / "project").mkdir()
        (state / "folders.txt").write_text(f"{home}\n{home.anchor}\n{state}\n{state / 'inbox'}\n", "utf-8")
        with patch.object(tg, "STATE", state):
            self.assertEqual(tg.folders(), [tg.DESKTOP.resolve()])
            self.assertFalse(tg.allowed_folder(home / "project"))

    def test_inbox_cleanup_removes_only_old_attachments(self):
        state = Path(tempfile.mkdtemp())
        with patch.object(tg, "STATE", state):
            tg.clean_inbox()
            inbox = state / "inbox"
            inbox.mkdir()
            old, fresh, own = (inbox / name for name in ("a" * 24 + ".jpg", "b" * 24 + ".pdf", "заметки.txt"))
            for file in (old, fresh, own):
                file.write_bytes(b"x")
            for file, days in ((old, 15), (fresh, 13), (own, 400)):
                stamp = time.time() - days * 86400
                os.utime(file, (stamp, stamp))
            tg.clean_inbox()
        self.assertEqual({p.name for p in inbox.iterdir()}, {fresh.name, own.name})

    async def test_first_local_message_before_telegram_followup(self):
        self.server.cli = "tid"
        self.server.first_pending = True
        self.server.cli_started = True
        self.server.current_cli = AsyncMock(return_value="tid")
        self.server.events = asyncio.Queue()
        self.server.events.put_nowait(msg("Уточнение"))
        self.server.events.put_nowait(msg("/off"))
        async def resume(tid):
            self.server.first_pending = False
            return "local"
        self.server.resume_cli = AsyncMock(side_effect=resume)
        with (patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=False),
              patch.object(tg, "cli_pid", return_value=1), patch.object(tg, "poll", side_effect=self.wait_poll)):
            await tg.listen(self.server, self.bot, 7, 1)
        self.server.resume_cli.assert_awaited_once_with("tid")
        method, params = self.server.call.await_args.args
        self.assertEqual((method, params["expectedTurnId"]), ("turn/steer", "local"))

    async def test_switch_or_exit_before_delivery(self):
        for pids, targets in [([1, 1, None], ["tid"]), ([1, 1, 1], ["tid", "another"])]:
            self.server.cli = "tid"
            self.server.current_cli = AsyncMock(side_effect=targets)
            self.server.events = asyncio.Queue()
            self.server.events.put_nowait(msg("must not reach old thread"))
            with (patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=False),
                  patch.object(tg, "cli_pid", side_effect=pids), patch.object(tg, "poll", side_effect=self.wait_poll)):
                with self.assertRaises(tg.WaitForCli):
                    await tg.listen(self.server, self.bot, 7, 1)
            self.server.call.assert_not_called()

    async def wait_poll(self, *args):
        await asyncio.Future()

    async def test_wait_for_cli_and_off(self):
        self.server.cli = "tid"
        self.server.current_cli = AsyncMock(return_value="tid")
        self.server.connect.side_effect = [tg.WaitForCli(), None]
        self.server.events = asyncio.Queue()
        self.server.events.put_nowait(msg("/off"))
        with (patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=False),
              patch.object(tg, "cli_pid", return_value=1), patch.object(tg, "poll", side_effect=self.wait_poll),
              patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep):
            await tg.listen(self.server, self.bot, 7, 1)
        sleep.assert_awaited_once()
        self.assertEqual(self.server.connect.await_count, 2)
        self.bot.send_message.assert_awaited_once()

    async def test_task_sent_while_mcp_was_starting(self):
        self.server.cli = "tid"
        self.server.current_cli = AsyncMock(return_value="tid")
        self.server.events = asyncio.Queue()
        async def receive(bot, events, started):
            self.assertEqual(started, 100)
            await events.put(msg("Первая задача"))
            await events.put(msg("/off"))
            await asyncio.Future()
        with (patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=False),
              patch.object(tg, "cli_pid", return_value=1), patch.object(tg, "poll", side_effect=receive)):
            await tg.listen(self.server, self.bot, 7, 1, started=100)
        self.assertEqual(self.server.call.await_args.args[0], "turn/start")

    async def test_resume_exact_thread_and_preserve_settings(self):
        c = tg.Codex()
        c.current_cli = AsyncMock(return_value="cli-id")
        c.call = AsyncMock(side_effect=[
            {"thread": {"id": "cli-id"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)},
            {"data": [{"status": "inProgress", "id": "ongoing"}]}])
        def read(path, *args, **kwargs):
            self.assertNotEqual(path.name, "cli.json")
            raise FileNotFoundError
        with patch.object(Path, "read_text", read):
            self.assertEqual(await c.connect(), "ongoing")
        self.assertEqual(c.thread, "cli-id")
        self.assertEqual(c.call.await_args_list[0].args, ("thread/resume", {"threadId": "cli-id", "excludeTurns": True}))

    async def test_no_guess_when_ambiguous(self):
        c = tg.Codex()
        c.current_cli = AsyncMock(return_value=None)
        c.call = AsyncMock()
        with self.assertRaises(tg.WaitForCli):
            await c.connect()
        c.call.assert_not_called()

    async def test_new_empty_thread_needs_no_history(self):
        c = tg.Codex()
        c.cli = c.thread = "cli"
        c.call = AsyncMock(return_value={"thread": {"id": "new"}, "sandbox": {"type": "workspaceWrite"},
                                         "cwd": str(tg.DESKTOP)})
        self.assertIsNone(await c.connect(new=True))
        self.assertEqual(c.cli, "cli")
        self.assertEqual(c.thread, "new")
        self.assertEqual([x.args[0] for x in c.call.await_args_list], ["thread/start", "thread/unsubscribe"])

    async def test_switch_and_detach(self):
        await self.chat.attach()
        await self.chat.update(msg("/new"))
        self.server.connect.assert_awaited_with(new=True)
        await self.chat.update(msg("/cli"))
        self.server.connect.assert_awaited_with(new=False)
        self.chat.turn = "running"
        self.assertFalse(await self.chat.update(msg("/off")))
        self.server.call.assert_not_called()

    async def test_answer_with_table_is_rich_and_falls_back_to_text(self):
        table = "| a | b |\n|---|---|\n| 1 | 2 |"
        self.bot.send_rich_message.return_value = Obj(message_id=21)
        self.assertEqual(await tg.deliver(self.bot, 7, table, claude=True), [21])
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.bot.send_rich_message.await_args.args[1].blocks[1].type, "table")
        self.assertEqual(await tg.deliver(self.bot, 7, "Готово.", claude=True), [15])
        self.bot.send_rich_message.reset_mock()
        self.bot.send_message.reset_mock()
        self.bot.send_rich_message.side_effect = TelegramBadRequest(Mock(), "Bad Request: RICH_MESSAGE_INVALID")
        self.assertEqual(await tg.deliver(self.bot, 7, table, claude=True), [15])
        self.assertEqual(self.bot.send_rich_message.await_count, 2)  # Второй раз без значка.
        self.bot.send_message.assert_awaited_once()

    async def test_rich_answer_retries_and_leaves_deleted_topic(self):
        self.bot.send_rich_message.side_effect = [
            TelegramNetworkError(Mock(), "сбой"), TelegramBadRequest(Mock(), "Bad Request: message thread not found"), Obj(message_id=21)]
        agent_icons.TOPIC.set(55)
        self.addCleanup(agent_icons.LOST.discard, 55)
        with patch.object(agent_icons.asyncio, "sleep", AsyncMock()):
            self.assertEqual(await tg.deliver(self.bot, 7, "- a", claude=False), [21])
        self.assertIn(55, agent_icons.LOST)
        self.assertNotIn("message_thread_id", self.bot.send_rich_message.await_args.kwargs)
        self.bot.send_message.assert_not_called()

    async def test_edit_uses_rich_message(self):
        edit = {"name": "edit", "arguments": {"message_id": 5, "text": "# Итог"}}
        with patch.object(tg, "owner_id", return_value=7):
            await tg.mcp_call(self.bot, edit)
            self.assertIn("rich_message", self.bot.edit_message_text.await_args.kwargs)
            self.bot.edit_message_text.side_effect = [TelegramBadRequest(Mock(), "Bad Request: RICH"), None]
            await tg.mcp_call(self.bot, edit)
            self.assertEqual(self.bot.edit_message_text.await_args.args, ("Итог",))

    async def test_photo(self):
        with patch.object(tg, "STATE", Path.cwd()), patch.object(Path, "mkdir"):
            update = msg("проверь")
            update.message.photo = [Obj(file_size=2000)]
            items = await tg.user_input(self.bot, update.message)
            self.assertEqual(items[1]["type"], "localImage")
            self.bot.download.assert_awaited_once()

    async def test_file(self):
        with patch.object(tg, "DESKTOP", Path.cwd()):
            for path in ["../desktop.ini", ".gitignore", "../Demo/.env", sys.executable]:
                with self.assertRaises((ValueError, OSError)):
                    tg.attachment(path)
            with patch.object(tg, "owner_id", return_value=7):
                await tg.mcp_call(self.bot, {"name": "send", "arguments": {"files": ["README.md"], "chat_id": 666}})
                self.assertEqual(self.bot.send_document.await_args.args[0], 7)

    def test_file_formats_and_reasons(self):
        root = Path(tempfile.mkdtemp()).resolve()
        (root / ".git").mkdir()
        def check(name, data=b"PK"):
            (root / name).write_bytes(data)
            return tg.attachment(name)
        with patch.object(tg, "DESKTOP", root), patch.object(tg, "STATE", root / ".state"):
            for name in ("plugin.elyx", "A.ZIP", "data.json", "song.m4a", "main.py", "app.ts"):
                self.assertEqual(check(name), root / name)
            for name, reason in (("setup.exe", "Формат .exe не разрешён"), ("LICENSE", "без расширения"),
                                 (".git/a.txt", "скрытых"), ("CLAUDE.md", "для агентов"), ("my_token.zip", "по имени")):
                with self.assertRaisesRegex(tg.FileError, reason):
                    check(name)
            with self.assertRaisesRegex(tg.FileError, "не найден"):
                tg.attachment("missing.zip")
            with self.assertRaisesRegex(tg.FileError, "Папка не разрешена"):
                tg.attachment(sys.executable)
            with (root / "big.zip").open("wb") as file:
                file.truncate(50_000_001)
            with self.assertRaisesRegex(tg.FileError, "50 МБ"):
                tg.attachment("big.zip")

    def test_secrets_in_code_and_json(self):
        root = Path(tempfile.mkdtemp()).resolve()
        value = "abcdef" * 4
        with patch.object(tg, "DESKTOP", root), patch.object(tg, "STATE", root / ".state"):
            for name, text in (("a.json", f'{{"access_token": "{value}"}}'), ("a.py", f"API_KEY = '{value}'"),
                               ("a.ts", f'const token: string = "{value}"'), ("a.php", f"['password' => '{value}']"),
                               ("a.js", f"x = 'sk-{value}'"), ("a.yaml", f"password: {value}"), ("a.txt", f"token={value}")):
                for encoding in ("utf-8", "utf-16"):
                    (root / name).write_text(text, encoding)
                    with self.subTest(name, encoding=encoding), self.assertRaisesRegex(tg.FileError, "похожая на пароль") as error:
                        tg.attachment(name)
                    self.assertNotIn(value, str(error.exception))
            for name, text in (("ok.py", "token = read()\ndef f(token: str): ..."), ("ok.json", '{"max_tokens": 100}')):
                (root / name).write_text(text, "utf-8")
                self.assertEqual(tg.attachment(name), root / name)

    def test_file_lines_of_claude_answer(self):
        text, files = tg.file_lines("Готово.\n[[telegram-file: C:\\Мои [1]\\a.elyx]]\n`[[telegram-file: \"b.zip\"]]`")
        self.assertEqual((text, files), ("Готово.", ["C:\\Мои [1]\\a.elyx", "b.zip"]))
        for text in ("```\n[[telegram-file: a.zip]]\n```", "Строка [[telegram-file: a.zip]] в тексте", " a\n"):
            self.assertEqual(tg.file_lines(text), (text, []))

    async def test_lock(self):
        with patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=True), patch.object(tg, "telegram") as connect:
            await tg.run()
            connect.assert_not_called()

    def test_long_text(self):
        result = [text for text, _ in tg.chunks("API_KEY=hidden\n" + "я" * 8000)]
        self.assertEqual(len(result), 3)
        self.assertNotIn("hidden", "".join(result))

    def test_filter_hides_whole_private_key_and_keeps_ordinary_names(self):
        for text in ("git checkout task-fix-login-page-bug", "disk-cleanup-utility-tests.md"):
            self.assertEqual(tg.clean(text), text)
        self.assertNotIn("abcdef", tg.clean("OPENAI=sk-" + "abcdef" * 4))
        header = "PRIVATE KEY-----"
        key = f"до\n-----BEGIN RSA {header}\nMIIEbody\nline\n-----END RSA {header}\nпосле"
        self.assertEqual(tg.clean(key), "до\n[скрыто]\nпосле")

    async def test_blank_text_does_not_block_file(self):
        with patch.object(tg, "DESKTOP", Path.cwd()):
            await tg.deliver(self.bot, 7, " \n", ["README.md"])
        self.bot.send_message.assert_not_called()
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(list(tg.chunks("a\n ")), [("a", [])])

    def test_mcp(self):
        requests = [{"jsonrpc":"2.0", "id":1, "method":"initialize", "params":{"protocolVersion":"2025-06-18"}},
                    {"jsonrpc":"2.0", "method":"notifications/initialized"}, {"jsonrpc":"2.0","id":2,"method":"tools/list"}]
        out = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "telegram_bridge.py", "--mcp"],
                             input="\n".join(map(json.dumps, requests))+"\n", encoding="utf-8", capture_output=True, check=True, timeout=30)
        result = list(map(json.loads, out.stdout.splitlines()))
        self.assertEqual([t["name"] for t in result[1]["result"]["tools"]], ["send", "edit", "react"])


if __name__ == "__main__":
    unittest.main()

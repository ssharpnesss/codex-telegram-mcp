import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch
from datetime import datetime, UTC

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import RichMessage

import agent_icons
import agents
import guest_access
import telegram_bridge as tg
import telegram_mcp
from test_bridge import click, msg


class GuestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.enterContext(patch.object(tg, "STATE", root))
        self.enterContext(patch.object(tg, "DESKTOP", root))
        self.bot = AsyncMock()
        self.bot.id = 42
        self.rpc = Obj(thread="main", cli="main", cwd=root, first_pending=False, events=asyncio.Queue(),
                       call=AsyncMock(side_effect=self.rpc_answer), write=Mock())
        self.chat = tg.Chat(self.bot, 7, self.rpc)
        self.chat.active = True
        self.panel = agents.Panel(self.chat, 100)

    def rpc_answer(self, method, params):
        if method == "config/read":
            return {"config": {"mcp_servers": {"telegram": {}, "other": {}}}}
        if method == "thread/start":
            config = params["config"]
            if "sandbox" in params:
                write = params["sandbox"] == "workspace-write"
                net, profile = config["sandbox_workspace_write.network_access"], None
            else:
                profile = config["default_permissions"]
                write = config[f"permissions.{profile}.filesystem"][":workspace_roots"]["."] == "write"
                net = config[f"permissions.{profile}.network.enabled"]
            return {"thread": {"id": "g" + Path(params["cwd"]).name}, "cwd": params["cwd"], "approvalPolicy": "never",
                    "sandbox": {"type": "workspaceWrite", "networkAccess": net, "writableRoots": []} if write
                    else {"type": "readOnly", "networkAccess": net},
                    "activePermissionProfile": {"id": profile} if profile else None}
        if method == "turn/start":
            return {"turn": {"id": "t" + params["threadId"]}}
        return {}

    async def guest(self, text, uid=8):
        result = await self.panel.update(msg(text, uid, uid))
        await self.sent()
        return result

    async def sent(self):
        await asyncio.gather(*self.panel.guests.senders.values())

    async def test_only_real_owner_can_grant_and_revoke(self):
        await self.guest("/id")
        self.assertEqual(self.bot.send_message.await_args.args[0], 8)
        self.assertIn("8", self.bot.send_message.await_args.args[1])
        forwarded = msg("/grant 8")
        forwarded.message.forward_origin = Obj()
        for update in (forwarded, msg("/grant 8", 8, 8), msg("/grant 8", 7, 7, "group"),
                       msg("/grant 8", 7, 8), msg("/grant 8", 8, 7), msg("/grant -8"), msg("/grant @guest")):
            await self.panel.update(update)
        await self.guest("task")
        self.assertFalse(any(c.args[0] == "thread/start" for c in self.rpc.call.await_args_list))
        await self.panel.update(msg("/grant 8"))
        await self.guest("/grant 9")
        await self.guest("/revoke 8")
        await self.guest("task", 9)
        self.panel = agents.Panel(self.chat, 100)
        await self.panel.update(msg("/access"))
        self.assertIn("8", self.bot.send_message.await_args.args[1])
        await self.guest("task")
        self.assertEqual(self.rpc.call.await_args.args[1]["threadId"], "g8")
        self.bot.id = 43
        self.panel = agents.Panel(self.chat, 100)
        self.rpc.call.reset_mock()
        await self.guest("task")
        self.rpc.call.assert_not_called()

    async def test_guest_private_text_only_no_panel_or_approvals(self):
        await self.panel.update(msg("/grant 8"))
        self.bot.reset_mock()
        for text in ("/off", "/new", "/stop codex", "/agent a codex", "/claude text", "/to codex test", "/status"):
            self.assertTrue(await self.guest(text))
        group = msg("task", 8, 8, "group")
        robot = msg("task", 8, 8)
        robot.message.from_user.is_bot = True
        quote = msg("task", 8, 8)
        quote.message.forward_origin = Obj()
        photo = msg(None, 8, 8)
        photo.message.photo = [Obj(file_size=20)]
        for update in (group, robot, quote, photo, click("use:claude", 8), msg("task", 8, 7)):
            await self.panel.update(update)
        rich = msg(None, 8, 8)
        rich.message.rich_message = RichMessage.model_validate({"blocks": [{"type": "photo", "photo": [
            {"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]}]})
        await self.panel.update(rich)
        self.bot.download.assert_not_called()
        self.rpc.call.assert_not_called()
        self.assertFalse(any("Codex CLI" in c.args[1] for c in self.bot.send_message.await_args_list))
        await self.guest("hello")
        start = next(c.args[1] for c in self.rpc.call.await_args_list if c.args[0] == "thread/start")
        self.assertEqual(start["cwd"], str(tg.DESKTOP / "CodexGuests/8"))
        self.assertEqual(start["approvalPolicy"], "never")
        self.assertNotIn("sandbox", start)
        self.assertEqual(start["config"]["windows.sandbox"], "mxc")
        self.assertEqual(start["config"]["permissions.telegram_guest.filesystem"],
                         {":minimal": "read", ":workspace_roots": {".": "write"}})
        self.assertFalse(start["config"]["permissions.telegram_guest.network.enabled"])
        self.assertFalse(start["config"]["mcp_servers.telegram.enabled"])
        self.assertFalse(start["config"]["mcp_servers.other.enabled"])
        await self.panel.event({"method": "item/commandExecution/requestApproval", "id": 6,
                                "params": {"threadId": "g8", "turnId": "tg8", "command": "private"}})
        self.rpc.write.assert_called_once_with({"id": 6, "result": {"decision": "decline"}})
        self.assertIsNone(self.chat.turn)
        self.assertEqual(self.panel.selected, "codex")

    async def test_routes_final_answer_only_and_revoke_stops(self):
        for user in (8, 9):
            await self.panel.update(msg(f"/grant {user}"))
            await self.guest("task", user)
        self.bot.reset_mock()
        async def answer(thread, turn, phase="final_answer"):
            await self.panel.event({"method": "item/completed", "params": {
                "threadId": thread, "turnId": turn,
                "item": {"type": "agentMessage", "phase": phase, "text": "answer"}}}, notify=False)
            await self.sent()
        await answer("g8", "tg9")
        await answer("g8", "tg8", "commentary")
        await answer("main", "tg8")
        self.bot.send_message.assert_not_called()
        await answer("g9", "tg9")
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args, (9, "✨ answer"))
        await self.panel.update(msg("/revoke 8"))
        self.assertIn(("turn/interrupt", {"threadId": "g8", "turnId": "tg8"}),
                      [c.args for c in self.rpc.call.await_args_list])
        self.bot.reset_mock()
        await answer("g8", "tg8")
        self.bot.send_message.assert_not_called()
        self.rpc.call.reset_mock()
        await self.guest("again")
        self.panel = agents.Panel(self.chat, 100)
        await self.guest("once more")
        self.rpc.call.assert_not_called()

    async def test_limited_guest_chat_does_not_delay_others(self):
        await self.panel.update(msg("/grant 8"))
        released = asyncio.Event()
        async def send(uid, text, **_):
            if uid == 8 and not released.is_set():
                raise TelegramRetryAfter(method=None, message="test", retry_after=60)
            return Obj(message_id=1)
        self.bot.send_message.side_effect = send
        with patch.object(agent_icons.asyncio, "sleep", side_effect=lambda _: released.wait()):
            async with asyncio.timeout(2):
                await self.panel.update(msg("/id", 8, 8))
                await self.panel.update(msg("/status", 8, 8))
                await self.panel.update(msg("/access"))
                self.assertEqual({c.args[0] for c in self.bot.send_message.await_args_list}, {7})
                released.set()
                await self.sent()
        texts = [c.args[1] for c in self.bot.send_message.await_args_list if c.args[0] == 8]
        self.assertIn("ID 8", texts[0])
        self.assertIn("прислать задачу", texts[-1])

    async def test_revoke_drops_unsent_replies_and_queue_is_limited(self):
        await self.panel.update(msg("/grant 8"))
        self.bot.send_message.reset_mock()
        for _ in range(50):
            await self.panel.update(msg("/status", 8, 8))
        self.assertEqual(len(self.panel.guests.outbox[8]), guest_access.OUTBOX)
        sender = self.panel.guests.senders[8]
        await self.panel.update(msg("/revoke 8"))
        await asyncio.gather(sender, return_exceptions=True)
        self.assertEqual({c.args[0] for c in self.bot.send_message.await_args_list} - {7}, set())
        await self.guest("/id")
        self.assertEqual(self.bot.send_message.await_args.args[0], 8)
        self.assertEqual((self.panel.guests.senders, self.panel.guests.outbox), ({}, {}))

    def started(self):
        return [c.args[1] for c in self.rpc.call.await_args_list if c.args[0] == "thread/start"]

    async def test_owner_changes_rights_and_dialog_restarts(self):
        project = tg.DESKTOP / "Demo"
        project.mkdir()
        await self.panel.update(msg("/grant 8"))
        await self.guest("task")
        for text in ("net on", "write off", f"folder {project}", "limit 5"):
            await self.panel.update(msg(f"/access 8 {text}"))
        self.assertIn(("turn/interrupt", {"threadId": "g8", "turnId": "tg8"}),
                      [c.args for c in self.rpc.call.await_args_list])
        self.panel = agents.Panel(self.chat, 100)
        await self.guest("again")
        config = self.started()[-1]["config"]
        self.assertTrue(config["permissions.telegram_guest.network.enabled"])
        self.assertEqual(config["permissions.telegram_guest.filesystem"], {
            ":minimal": "read", ":workspace_roots": {".": "read"},
            str(project.resolve()): {".": "read", "**/.env*": "deny", "**/*.pem": "deny", "**/*.key": "deny"}})
        self.assertEqual(self.panel.guests.allowed[8].left(), 4)
        await self.panel.update(msg(f"/access 8 folder {project}"))
        self.assertEqual(self.panel.guests.allowed[8].folders, [])
        saved = dict(self.panel.guests.allowed)
        for text in ("net", "net yes", "limit -1", "folder Demo", f"folder {project.anchor}", "folder C:\\missing", "root on"):
            await self.panel.update(msg(f"/access 8 {text}"))
        self.assertEqual(self.panel.guests.allowed, saved)

    async def test_rights_buttons_belong_to_owner(self):
        await self.panel.update(msg("/grant 8"))
        markup = self.bot.send_message.await_args.kwargs["reply_markup"]
        data = markup.inline_keyboard[0][0].callback_data
        self.assertEqual(data, "guest:8:net-on")
        await self.panel.update(click(data, 8))
        self.assertFalse(self.panel.guests.allowed[8].net)
        for _ in range(2):
            await self.panel.update(click(data))
            self.assertTrue(self.panel.guests.allowed[8].net)
        self.assertIn("разрешена", self.bot.edit_message_text.await_args.args[0])
        await self.guest("/access 8 write off")
        self.assertTrue(self.panel.guests.allowed[8].write)

    async def test_daily_limit(self):
        await self.panel.update(msg("/grant 8"))
        await self.panel.update(msg("/access 8 limit 1"))
        async def finish():
            await self.panel.event({"method": "turn/completed", "params": {"threadId": "g8", "turn": {"id": "tg8", "status": "completed"}}})
        await self.guest("one")
        await finish()
        self.rpc.call.reset_mock()
        await self.guest("two")
        self.rpc.call.assert_not_called()
        self.assertIn("Лимит", self.bot.send_message.await_args.args[1])
        self.panel.guests.allowed[8].day = "2026-01-01"
        await self.guest("next day")
        self.assertEqual(self.rpc.call.await_args.args[0], "turn/start")

    async def test_old_guest_list_and_damaged_rights(self):
        path = self.panel.guests.path
        path.write_text("[8, 9]")
        self.assertEqual(agents.Panel(self.chat, 100).guests.allowed, {8: guest_access.Rights(), 9: guest_access.Rights()})
        for text in ('{"8": {"net": 1}}', '{"8": {"root": true}}', '{"8": []}', '{"8": {"limit": -1}}', '{"-8": {}}', '"8"', "[true]", "7"):
            path.write_text(text)
            self.assertIsNone(agents.Panel(self.chat, 100).guests.allowed, text)

    async def test_without_mxc_owner_is_warned_once(self):
        await self.panel.update(msg("/grant 8"))
        await self.panel.update(msg("/grant 9"))
        def old_codex(method, params):
            if method == "thread/start" and "sandbox" not in params:
                raise RuntimeError("Codex RPC")
            return self.rpc_answer(method, params)
        self.rpc.call.side_effect = old_codex
        self.bot.send_message.reset_mock()
        await self.guest("task")
        await self.guest("task", 9)
        self.assertEqual([p.get("sandbox") for p in self.started()], [None, "workspace-write", "workspace-write"])
        warnings = [c for c in self.bot.send_message.await_args_list if "без изоляции" in c.args[1]]
        self.assertEqual([c.args[0] for c in warnings], [7])
        await self.panel.update(msg("/access 8"))
        self.assertIn("другие файлы на ПК тоже", self.bot.send_message.await_args.args[1])

    async def test_working_isolation_is_never_weakened(self):
        await self.panel.update(msg("/grant 8"))
        await self.panel.update(msg("/grant 9"))
        await self.guest("task")
        def broken(method, params):
            if method == "thread/start":
                raise RuntimeError("Codex RPC")
            return self.rpc_answer(method, params)
        self.rpc.call.side_effect = broken
        await self.guest("task", 9)
        self.assertFalse(any("sandbox" in p for p in self.started()))
        self.assertNotIn(9, self.panel.guests.dialogs)

    async def test_rejects_unsafe_sandbox(self):
        await self.panel.update(msg("/grant 8"))
        def unsafe(method, params):
            result = self.rpc_answer(method, params)
            if method == "thread/start":
                result["sandbox"]["type"] = "dangerFullAccess"
            return result
        self.rpc.call.side_effect = unsafe
        await self.guest("try")
        self.assertFalse(any(c.args[0] == "turn/start" for c in self.rpc.call.await_args_list))

    async def test_guest_messages_do_not_subscribe_owner_or_steer_other_turns(self):
        await self.panel.update(msg("/grant 8"))
        await self.panel.update(msg("/grant 9"))
        self.rpc.current_cli = AsyncMock(return_value="main")
        self.rpc.resume_cli = AsyncMock(return_value=None)
        receiver = telegram_mcp.Receiver()
        def update(number, text, uid=8, when=101):
            u = msg(text, uid, uid)
            u.update_id = number
            u.message.date = datetime.fromtimestamp(when, UTC)
            return u
        batch = [update(1, "stale", when=99), update(2, "first"), update(3, "busy"),
                 update(4, "second", 9), update(5, "/stop"), update(6, "/off")]
        async def batches(**kwargs):
            if kwargs["offset"] is None:
                return batch
            self.assertIsNone(receiver.subscribed)
            self.rpc.resume_cli.assert_not_awaited()
            self.assertEqual(kwargs["offset"], 7)
            self.assertEqual([c.args[1]["threadId"] for c in self.rpc.call.await_args_list
                              if c.args[0] == "turn/start"], ["g8", "g9"])
            self.rpc.call.assert_awaited_with("turn/interrupt", {"threadId": "g8", "turnId": "tg8"})
            return [update(7, "/off", 7)]
        self.bot.get_updates.side_effect = batches
        with (patch.object(tg, "owner_id", return_value=7), patch.object(tg, "claude_active", return_value=False),
              patch.object(tg, "cli_pid", return_value=91)):
            await receiver.receive(self.chat, 91, 100)
        self.assertEqual(receiver.offset, 8)

    async def test_corrupt_guest_file_closes_access(self):
        self.panel.guests.path.write_bytes(b"malformed")
        self.panel = agents.Panel(self.chat, 100)
        await self.guest("task")
        await self.panel.update(msg("/grant 8"))
        await self.guest("task")
        self.rpc.call.assert_not_called()
        self.assertEqual(self.panel.guests.path.read_bytes(), b"malformed")

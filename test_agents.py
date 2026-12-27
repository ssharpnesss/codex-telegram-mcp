import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import RichMessage

import agents
import agent_icons
import claude_live
import telegram_bridge as tg
from test_bridge import click, msg


class ProgressTests(unittest.TestCase):
    def test_codex_usage_and_duration(self):
        state = agents.Progress("codex", "Codex", Path("Desktop"))
        state.start("a", 100, "Тесты")
        for value in (1240, 1530):
            state.event("thread/tokenUsage/updated", {"turnId": "a", "tokenUsage": {
                "total": {"totalTokens": value, "cachedInputTokens": 982}}})
        state.event("turn/plan/updated", {"turnId": "a", "plan": [
            {"step": "Собрать", "status": "completed"}, {"step": "Проверить", "status": "inProgress"}]})
        state.event("item/started", {"turnId": "a", "item": {"type": "commandExecution",
                    "command": "private command", "commandActions": [{"type": "read", "name": "tests.py"}]}})
        text = state.describe(165)
        for part in ("1 мин 5 с", "1 530", "из кэша 982", "Проверить", "tests.py", "1/2"):
            self.assertIn(part, text)
        self.assertNotIn("private command", text)
        state.finish("completed", 170)
        self.assertIn("1 мин 10 с", state.describe(500))
        state.start("b", 200, "Вторая")
        state.event("thread/tokenUsage/updated", {"turnId": "b", "tokenUsage": {"total": {"totalTokens": 1580}}})
        state.event("item/started", {"turnId": "a", "item": {"type": "webSearch"}})
        self.assertIn("50", state.describe(201))
        self.assertNotIn("Проверить", state.describe(201))

    def test_only_exact_thread_usage_from_history(self):
        root = Path(tempfile.mkdtemp())
        path = root / "rollout-date-thread.jsonl"
        def line(value):
            return json.dumps({"type": "event_msg", "payload": {"type": "token_count",
                              "info": {"total_token_usage": {"total_tokens": value, "cached_input_tokens": 15}}}}) + "\n"
        start = '{"type":"event_msg","payload":{"type":"task_started","turn_id":"a"}}\n'
        long_task = '{"type":"response_item","text":"' + "x" * 2_100_000 + '"}\n'
        path.write_text(line(120) + start + long_task + line(500) + '{"incomplete"', "utf-8")
        with patch.object(agents, "SESSIONS", root):
            self.assertEqual(agents.history_usage(path, "thread", "a"), (500, 120, 15))
            self.assertEqual(agents.history_usage(path, "thread", "b"), (500, None, 15))
            self.assertEqual(agents.history_usage(path, "other"), (None, None, None))
        self.assertEqual(agents.history_usage(path, "thread"), (None, None, None))


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.send_message.return_value = Obj(message_id=15)
        self.rpc = Obj(thread="main", cli="main", cwd=tg.DESKTOP, first_pending=False, events=asyncio.Queue(),
                       call=AsyncMock(return_value={"turn": {"id": "turn1"}}), write=Mock())
        self.chat = tg.Chat(self.bot, 7, self.rpc)
        self.chat.active = True
        self.panel = agents.Panel(self.chat, 100)
        self.window = Obj(pid=42, sid="first", cwd=tg.DESKTOP, status="idle", pipe="local")
        self.windows = self.enterContext(patch.object(agents, "windows", return_value=[self.window]))

    async def test_dashboard_routing_and_stale_stop(self):
        await self.panel.update(msg("/status", user=8))
        self.bot.send_message.assert_not_called()
        await self.panel.update(msg("/codex Проверь проект"))
        self.assertEqual(self.rpc.call.await_args.args[1]["input"][0]["text"], "Проверь проект")
        await self.panel.update(msg("/status"))
        reply = self.bot.send_message.await_args
        self.assertIn("Codex CLI", reply.args[1])
        self.assertIn("Проверь проект", reply.args[1])
        rows = reply.kwargs["reply_markup"].inline_keyboard
        stop = next(b.callback_data for row in rows for b in row if b.callback_data.startswith("stop:"))
        await self.panel.update(click("use:claude"))
        self.assertEqual(self.panel.selected, "claude")
        await self.panel.update(click(stop, user=8))
        self.rpc.call.assert_awaited_once()
        await self.panel.event({"method": "turn/completed", "params": {"threadId": "main",
                                "turn": {"id": "turn1", "status": "completed"}}})
        self.rpc.call.return_value = {"turn": {"id": "next"}}
        await self.panel.update(msg("/codex Новая задача"))
        await self.panel.update(click(stop))
        self.assertEqual(self.rpc.call.await_count, 2)
        await self.panel.update(msg("/stop codex"))
        self.rpc.call.assert_awaited_with("turn/interrupt", {"threadId": "main", "turnId": "next"})

    async def test_agent_icons_and_offsets(self):
        for key in ("codex", "claude"):
            state = self.panel.states[key]
            state.start(key, 101, "Проверка 🪙")
            state.step = "Читает example.py" if key == "codex" else "Правит example.py"
        await self.panel.dashboard()
        call = self.bot.send_message.await_args
        text = call.args[1].encode("utf-16-le")
        icons = {}
        for entity in call.kwargs["entities"]:
            raw = text[2*entity.offset:2*(entity.offset+entity.length)]
            icons[entity.custom_emoji_id] = raw.decode("utf-16-le")
        self.assertEqual(icons[agent_icons.icon_id("read")], "📄")
        self.assertEqual(icons[agent_icons.icon_id("write", True)], "🛠️")
        self.assertEqual(icons["5294009790362594584"], "✨")
        self.assertEqual(icons["5294034486424547063"], "✨")
        buttons = {b.callback_data: b for row in call.kwargs["reply_markup"].inline_keyboard for b in row}
        self.assertEqual(buttons["use:claude"].icon_custom_emoji_id, agent_icons.icon_id("logo", True))
        self.panel.selected = "codex"
        await self.panel.event({"claude": "claude", "turn": "claude", "ok": True, "answer": "Сделано"})
        reply = self.bot.send_message.await_args
        self.assertTrue(reply.args[1].startswith("✨ Сделано"))
        self.assertEqual(reply.kwargs["entities"][0].custom_emoji_id, agent_icons.icon_id("logo", True))

    async def test_emoji_denied_falls_back_to_plain_buttons(self):
        self.bot.send_message.side_effect = [
            agents.TelegramBadRequest(method=None, message="CUSTOM_EMOJI_INVALID"), Obj(message_id=7)]
        await self.panel.dashboard()
        sent = self.bot.send_message.await_args
        self.assertIsNone(sent.kwargs["entities"])
        self.assertTrue(all(b.icon_custom_emoji_id is None for row in sent.kwargs["reply_markup"].inline_keyboard
                            for b in row))

    async def test_long_codex_reply_keeps_each_logo(self):
        await self.chat.say("Д" * 5000)
        self.assertEqual(self.bot.send_message.await_count, 2)
        for call in self.bot.send_message.await_args_list:
            self.assertTrue(call.args[1].startswith("✨ Д"))
            self.assertEqual(call.kwargs["entities"][0].custom_emoji_id, agent_icons.icon_id("logo"))

    async def test_answer_and_approval_survive_telegram_failure(self):
        self.chat.turn = "t"
        self.panel.states["codex"].start("t", 100)
        failures = [TelegramNetworkError(method=None, message="test"),
                    TelegramRetryAfter(method=None, message="test", retry_after=7)]
        for event in ({"method": "item/completed", "params": {"threadId": "main", "turnId": "t",
                          "item": {"type": "agentMessage", "phase": "final_answer", "text": "Результат"}}},
                      {"method": "item/commandExecution/requestApproval", "id": 5,
                       "params": {"threadId": "main", "turnId": "t", "command": "Результат"}}):
            self.bot.send_message.reset_mock()
            self.bot.send_message.side_effect = [*failures, Obj(message_id=20)]
            with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
                await self.panel.event(event)
            self.assertEqual(self.bot.send_message.await_count, 3)
            self.assertIn("Результат", self.bot.send_message.await_args.args[1])
            self.assertEqual([x.args[0] for x in sleep.await_args_list], [5, 7])
        self.assertEqual(next(iter(self.chat.buttons.values()))[:2], (5, 20))

    async def test_long_outage_and_panel_refresh_are_not_retried_forever(self):
        error = TelegramNetworkError(method=None, message="test")
        self.bot.send_message.side_effect = self.bot.edit_message_text.side_effect = error
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(TelegramNetworkError):
                await self.panel.dashboard(edit=15)
            sleep.assert_not_awaited()
            with patch.object(agent_icons.time, "monotonic", side_effect=[0, 100, 400]):
                with self.assertRaises(TelegramNetworkError):
                    await self.panel.say("Ответ")
            sleep.assert_awaited_once()

    async def test_new_dialog_skips_taken_name(self):
        self.rpc.call.return_value = {"thread": {"id": "x"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)}
        await self.panel.update(msg("/agent codex3 codex"))
        await self.panel.update(msg("/new"))
        self.assertEqual(self.panel.selected, "codex4")

    async def test_separate_codex_agent_receives_only_its_events(self):
        self.rpc.call.side_effect = [
            {"thread": {"id": "second"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)},
            {"turn": {"id": "t2"}}, {"turn": {"id": "t1"}}, {}]
        await self.panel.update(msg("/agent tests codex"))
        await self.panel.update(msg("Проверить"))
        await self.panel.update(msg("/codex Первая"))
        self.assertEqual([x.args[1].get("threadId") for x in self.rpc.call.await_args_list], [None, "second", "main"])
        self.assertEqual(self.chat.turn, "t1")
        self.bot.reset_mock()
        for thread in ("outside", "second"):
            await self.panel.event({"method": "item/completed", "params": {"threadId": thread, "turnId": "t2",
                "item": {"type": "agentMessage", "phase": "final_answer", "text": "Результат"}}})
        self.bot.send_message.assert_awaited_once()
        self.assertIn("tests", self.bot.send_message.await_args.args[1])
        self.assertIn("токенов за задачу", self.bot.send_message.await_args.args[1])
        await self.panel.update(msg("/stop"))
        self.rpc.call.assert_awaited_with("turn/interrupt", {"threadId": "second", "turnId": "t2"})

    async def test_forwarded_command_cannot_select_or_start_claude(self):
        update = msg("/claude Привет")
        update.message.forward_origin = Obj()
        await self.panel.update(update)
        self.assertEqual(self.panel.selected, "codex")
        self.assertIn("Переслан", self.rpc.call.await_args.args[1]["input"][0]["text"])

    async def test_watch_edits_one_message_and_ends_on_completion(self):
        state = self.panel.states["claude"]
        state.start("current", 100)
        with patch.object(agents.time, "monotonic", return_value=200):
            await self.panel.update(click("watch"))
            await self.panel.refresh()
            self.bot.edit_message_text.assert_awaited_once()
        with patch.object(agents.time, "monotonic", return_value=215):
            await self.panel.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 15)
        state.finish("completed", 225)
        await self.panel.refresh()
        self.assertIsNone(self.panel.watch)
        self.assertIn("Готово", self.bot.edit_message_text.await_args.args[0])
        self.bot.send_message.assert_not_called()

    async def test_directed_question_and_text_with_slash_are_not_commands(self):
        self.chat.question = (45, [{"id": "q"}], {})
        await self.panel.update(click("use:claude"))
        await self.panel.update(msg("/to codex Первый"))
        self.rpc.write.assert_called_once_with({"id": 45, "result": {"answers": {"q": {"answers": ["Первый"]}}}})
        await self.panel.update(msg("/to codex /new"))
        self.assertEqual(self.rpc.call.await_args.args[1]["input"][0]["text"], "/new")
        self.assertEqual(self.panel.selected, "claude")

    async def test_project_must_be_visible_and_inside_desktop(self):
        for value in ("..", ".codex", "C:\\", "missing-agent-project-481"):
            await self.panel.update(msg("/agent invalid codex " + value))
        self.assertEqual(self.panel.selected, "codex")
        self.rpc.call.assert_not_called()

    async def test_agent_in_folder_outside_desktop(self):
        state, code = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()).resolve()
        (code / "Demo481").mkdir()
        (state / "folders.txt").write_text(str(code), "utf-8")
        with patch.object(tg, "STATE", state):
            await self.panel.update(msg("/agent first claude Demo481"))
            await self.panel.update(msg(f"/agent second claude {code / 'Demo481'}"))
            for value in (str(code.parent), str(code / ".."), code.drive + "Demo481"):
                await self.panel.update(msg("/agent third claude " + value))
        self.assertEqual({n: s.cwd for n, s in self.panel.states.items() if n in ("first", "second", "third")},
                         {"first": code / "Demo481", "second": code / "Demo481"})

    async def test_agent_by_name_of_remembered_folder(self):
        state, code = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()).resolve()
        for name in ("Demo481", "Other481"):
            (code / name).mkdir()
        (state / "folders.txt").write_text(str(code / "Demo481"), "utf-8")
        with patch.object(tg, "STATE", state):
            await self.panel.update(msg("/agent first claude Demo481"))
            await self.panel.update(msg("/agent second claude Other481"))
        self.assertEqual(self.panel.states["first"].cwd, code / "Demo481")
        self.assertNotIn("second", self.panel.states)

    async def test_folder_of_open_claude_window_is_added(self):
        state, project = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()).resolve()
        (state / "sessions").mkdir()
        row = {"pid": 42, "kind": "interactive", "entrypoint": "cli", "procStart": "116444736000000000", "cwd": str(project),
               "sessionId": "12345678-1234-5678-1234-567812345678", "pidDomain": "win"}
        (state / "sessions/42.json").write_text(json.dumps(row), "utf-8")
        process = Obj(name=lambda: "claude.exe", create_time=lambda: 0)
        with (patch.object(tg, "STATE", state), patch.object(claude_live, "HOME", state),
              patch.object(claude_live.psutil, "Process", return_value=process)):
            self.assertEqual(claude_live.current(42).cwd, project)
            self.assertTrue(tg.allowed_folder(project))

    async def test_formatting_survives_denied_emoji(self):
        self.bot.send_message.side_effect = [
            agents.TelegramBadRequest(method=None, message="CUSTOM_EMOJI_INVALID"), Obj(message_id=7)]
        await self.panel.say("Файл `run.py`")
        first, second = (c.kwargs["entities"] for c in self.bot.send_message.await_args_list)
        self.assertEqual([e.type for e in first], ["custom_emoji", "code"])
        text = self.bot.send_message.await_args.args[1]
        self.assertEqual([(e.type, text[e.offset:e.offset+e.length]) for e in second], [("code", "run.py")])

    async def test_answer_is_sent_plain_when_formatting_is_denied(self):
        denied = agents.TelegramBadRequest(method=None, message="ENTITY_INVALID")
        self.bot.send_message.side_effect = [denied, denied, Obj(message_id=7)]
        await self.panel.say("Файл `run.py`")
        self.assertEqual(self.bot.send_message.await_args.args[1], "✨ Файл run.py")
        self.assertIsNone(self.bot.send_message.await_args.kwargs["entities"])

    async def test_label_of_agent_and_formatting_in_answer(self):
        self.panel.add_claude("second", tg.DESKTOP)
        self.panel.states["second"].start("t", 100)
        answer = {"claude": "second", "turn": "t", "ok": True, "answer": "```py\nx = 1\n```"}
        await self.panel.event(answer)
        lead, code, summary = self.bot.send_rich_message.await_args.args[1].blocks
        self.assertEqual((lead.text[-1], code.text, code.language), ("[second] ", "x = 1", "py"))
        self.assertIn("Готово", summary.text[0])
        self.panel.states["second"].start("t", 100)
        self.bot.send_rich_message.side_effect = TelegramBadRequest(Mock(), "Bad Request")
        await self.panel.event(answer)
        sent = self.bot.send_message.await_args
        self.assertTrue(sent.args[1].startswith("✨ [second] x = 1\n\nГотово"))
        self.assertEqual([e.type for e in sent.kwargs["entities"]], ["custom_emoji", "pre"])

    async def test_maximum_panel_fits_and_buttons_target_correct_agents(self):
        for i in range(6):
            self.panel.add_claude(f"agent{i}", tg.DESKTOP)
        for s in self.panel.states.values():
            s.start("t", 100, "x" * 150)
            s.total = 1000000
            s.step = s.plan = s.note = "y" * 90
        await self.panel.dashboard(help_text=True)
        msg_args = self.bot.send_message.await_args
        self.assertLess(agent_icons.utf16(msg_args.args[1]), 4096)
        buttons = [b.callback_data for row in msg_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(len([s for s in buttons if s.startswith("stop:")]), 8)
        self.assertTrue(all(len(s.encode()) <= 64 for s in buttons))


    async def test_claude_button_and_command_use_open_window(self):
        with patch.object(asyncio, "create_subprocess_exec") as spawn:
            await self.panel.update(click("use:claude"))
            live = self.panel.claudes["claude"]
            self.assertEqual(live.window, self.window)
            self.assertIn("окно", self.bot.edit_message_text.await_args.args[0].lower())
            with patch.object(live, "start", new_callable=AsyncMock) as start:
                await self.panel.update(msg("Проверить проект"))
                start.assert_awaited_once_with("Проверить проект")
                await self.panel.update(msg("/codex"))
                await self.panel.update(msg("/claude Проверить снова"))
                start.assert_awaited_with("Проверить снова")
                self.assertEqual(self.panel.selected, "codex")
            spawn.assert_not_called()

    async def test_missing_window_opens_console_once_with_opus(self):
        self.windows.return_value = []
        with patch.object(claude_live.subprocess, "Popen") as launch, \
                patch.object(claude_live, "current", return_value=self.window):
            launch.return_value.poll.return_value = None
            await self.panel.update(click("use:claude"))
            await self.panel.update(msg("/claude"))
            launch.assert_called_once_with([str(claude_live.EXE), "--model", "claude-opus-5-6"],
                cwd=tg.DESKTOP, creationflags=claude_live.subprocess.CREATE_NEW_CONSOLE)
            self.assertEqual(self.panel.selected, "claude")
            await self.panel.close()
            launch.return_value.terminate.assert_not_called()

    async def test_model_only_for_next_visible_window(self):
        self.windows.return_value = []
        await self.panel.update(msg("/model sonnet"))
        await self.panel.update(msg("/model --anything"))
        with patch.object(claude_live.subprocess, "Popen") as launch, \
                patch.object(claude_live, "current", return_value=self.window):
            launch.return_value.poll.return_value = None
            await self.panel.update(msg("/claude"))
            self.assertEqual(launch.call_args.args[0][-1], "claude-sonnet-5-6")

    async def test_effort_before_launch_and_untrusted_inputs(self):
        self.windows.return_value = []
        for value in ("low", "medium", "high", "max", "xhigh"):
            await self.panel.update(msg("/effort claude " + value))
            self.assertEqual(self.panel.claudes["claude"].effort, value)
        await self.panel.update(msg("/effort claude high --tools all"))
        await self.panel.update(msg("/effort claude low", user=8))
        await self.panel.update(msg("/effort claude"))
        self.assertIn("xhigh", self.bot.send_message.await_args.args[1])
        with patch.object(claude_live.subprocess, "Popen") as launch, \
                patch.object(claude_live, "current", return_value=self.window):
            launch.return_value.poll.return_value = None
            await self.panel.update(click("use:claude"))
            self.assertEqual(launch.call_args.args[0][-2:], ["--effort", "xhigh"])
            await self.panel.update(msg("/effort default"))
            self.assertIsNone(self.panel.claudes["claude"].effort)
            launch.assert_called_once()

    async def test_codex_effort_uses_active_model_and_preserves_steer(self):
        thread = {"model": "demo", "reasoningEffort": "high"}
        def rpc(method, params):
            if method == "thread/read":
                return {"thread": thread}
            if method == "model/list":
                if "cursor" not in params:
                    return {"data": [], "nextCursor": "more"}
                return {"data": [{"model": "demo", "defaultReasoningEffort": "medium",
                                 "supportedReasoningEfforts": [{"reasoningEffort": e} for e in
                                                               ("medium", "high", "ultra")]}]}
            return {"turn": {"id": "test"}}
        self.rpc.call.side_effect = rpc
        await self.panel.update(msg("/effort"))
        info = self.bot.send_message.await_args.args[1]
        self.assertIn("high", info)
        self.assertIn("ultra", info)
        self.assertNotIn("max", info)
        await self.panel.update(msg("/effort ultra"))
        await self.panel.update(msg("/effort max"))
        self.assertIn("недоступен", self.bot.send_message.await_args.args[1])
        self.chat.turn = "ongoing"
        await self.panel.update(msg("Уточнение"))
        self.assertEqual(self.rpc.call.await_args.args[0], "turn/steer")
        self.assertNotIn("effort", self.rpc.call.await_args.args[1])
        self.chat.turn = None
        await self.panel.update(msg("Новая задача"))
        self.assertEqual(self.rpc.call.await_args.args[1]["effort"], "ultra")
        self.assertIsNone(self.panel.claudes["claude"].effort)
        self.chat.turn = None
        await self.panel.update(msg("/effort codex default"))
        await self.panel.update(msg("/codex Следующая"))
        self.assertEqual(self.rpc.call.await_args.args[1]["effort"], "medium")
        self.chat.turn = None
        await self.panel.update(msg("/effort high"))
        thread["model"] = "changed"
        await self.panel.update(msg("Тест"))
        self.assertNotIn("effort", self.rpc.call.await_args.args[1])

    async def test_effort_only_affects_named_codex(self):
        self.rpc.call.side_effect = [
            {"thread": {"id": "another"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)},
            {"thread": {"model": "demo"}},
            {"data": [{"id": "demo", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]},
            {"turn": {"id": "a"}}, {"thread": {"model": "demo"}}, {"turn": {"id": "b"}}]
        await self.panel.update(msg("/agent extra codex"))
        await self.panel.update(msg("/effort low"))
        await self.panel.update(msg("/codex Первая"))
        self.assertNotIn("effort", self.rpc.call.await_args.args[1])
        await self.panel.update(msg("/to extra Вторая"))
        self.assertEqual(self.rpc.call.await_args.args[1]["threadId"], "another")
        self.assertEqual(self.rpc.call.await_args.args[1]["effort"], "low")

    async def test_effort_of_separate_agent_and_forwarded_command(self):
        await self.panel.update(msg("/agent second claude"))
        await self.panel.update(msg("/effort xhigh"))
        agent = self.panel.claudes["second"]
        args = agent.args()
        self.assertEqual(args[args.index("--effort")+1], "xhigh")
        self.assertIsNone(self.panel.claudes["claude"].effort)
        update = msg("/effort max")
        update.message.forward_origin = Obj()
        with patch.object(agent, "start", new_callable=AsyncMock) as send:
            await self.panel.update(update)
            self.assertIn("Пересланное", send.await_args.args[0])
            self.assertEqual(agent.effort, "xhigh")

    async def test_multiple_claude_windows_and_stale_selection(self):
        other = Obj(sid="second", pid=99, cwd=tg.DESKTOP, status="idle", pipe="other")
        self.windows.return_value.append(other)
        agent = self.panel.claudes["claude"]
        with patch.object(agent, "start", new_callable=AsyncMock) as send, \
                patch.object(agent, "launch", new_callable=AsyncMock) as launch:
            await self.panel.update(msg("/claude"))
            self.assertEqual(self.panel.selected, "codex")
            rows = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([r[0].callback_data for r in rows], ["window:first", "window:second"])
            await self.panel.update(click("window:second", user=8))
            self.assertIsNone(agent.window)
            await self.panel.update(click("window:second"))
            self.assertIs(agent.window, other)
            other.status = "busy"
            await self.panel.update(msg("Пока занят"))
            self.windows.return_value = [self.window]
            await self.panel.update(msg("Не в соседнее окно"))
            self.windows.return_value = []
            await self.panel.update(click("window:second"))
            send.assert_not_called()
            launch.assert_not_called()

    async def test_live_reply_after_marker_only(self):
        agent = self.panel.claudes["claude"]
        f = Path(tempfile.mkdtemp()) / "session.jsonl"
        def line(kind, text, sid="first", **extra):
            message = {"role": kind, "content": text if kind == "user" else [{"type": "text", "text": text}],
                       "stop_reason": "end_turn"}
            return json.dumps(dict(type=kind, sessionId=sid, message=message, **extra)) + "\n"
        f.write_text(line("assistant", "earlier"), "utf8")
        self.window.history = lambda: f
        with patch.object(claude_live, "post") as post:
            await self.panel.update(msg("/claude вопрос"))
            marker = agent.state.turn
            post.assert_called_once_with(self.window, marker, "вопрос")
            with f.open("a", encoding="utf8") as out:
                out.write(line("assistant", "local"))
                out.write(line("user", f"[Telegram {marker}]", origin={"kind": "peer"}))
                out.write(line("assistant", "different", "second"))
                out.write(line("assistant", "child", isSidechain=True))
                out.write(line("user", [{"type": "tool_result"}]))
                out.write(line("assistant", "finish"))
            await self.panel.event(await asyncio.wait_for(self.rpc.events.get(), 2))
            text = self.bot.send_message.await_args.args[1]
            self.assertTrue(text.startswith("✨ finish"))
            self.assertFalse(any(x in text for x in ("earlier", "local", "different", "child")))

    async def test_pc_input_cannot_leak_to_telegram(self):
        agent = self.panel.claudes["claude"]
        file = Path(tempfile.mkdtemp()) / "session.jsonl"
        rows = [dict(type="user", sessionId="first", origin={"kind": "peer"}, message={"content": "[Telegram abc]"}),
                dict(type="user", sessionId="first", message={"content": "personal"})]
        file.write_text("".join(json.dumps(r)+"\n" for r in rows), "utf8")
        await agent.watch(self.window, file, 0, "abc")
        event = self.rpc.events.get_nowait()
        self.assertFalse(event["ok"])
        self.assertNotIn("personal", event["answer"])

    async def test_service_rows_do_not_interrupt_live_reply(self):
        # Так Claude Code записывает содержимое скилла, данные картинки и итог сжатия контекста.
        service = [dict(isMeta=True, sourceToolUseID="tool", message={"content": [{"type": "text", "text": "skill"}]}),
                   dict(isMeta=True, message={"content": "[Image: original 10x10]"}),
                   dict(isCompactSummary=True, message={"content": "summary"})]
        def rows(*extra):
            file = Path(tempfile.mkdtemp()) / "session.jsonl"
            items = [dict(type="user", isMeta=True, origin={"kind": "peer"}, message={"content": "[Telegram abc]"}),
                     *(dict(type="user", **r) for r in extra),
                     dict(type="assistant", message={"content": [{"type": "text", "text": "finish"}], "stop_reason": "end_turn"})]
            file.write_text("".join(json.dumps(dict(r, sessionId="first")) + "\n" for r in items), "utf8")
            return file
        agent = self.panel.claudes["claude"]
        await agent.watch(self.window, rows(*service), 0, "abc")
        self.assertEqual(self.rpc.events.get_nowait()["answer"], "finish")
        for kind in ("peer", "channel"):
            foreign = dict(isMeta=True, origin={"kind": kind}, message={"content": "other task"})
            await agent.watch(self.window, rows(foreign), 0, "abc")
            self.assertFalse(self.rpc.events.get_nowait()["ok"])

    async def test_parallel_claude_and_codex_with_usage_and_resume(self):
        await self.panel.update(msg("/agent second claude"))
        reader = asyncio.StreamReader()
        proc = Obj(stdout=reader, stdin=Mock(drain=AsyncMock()), returncode=0, wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)) as create:
            await self.panel.update(msg("/to second Проверь тесты"))
            await self.panel.update(msg("/codex Исправь текст"))
            self.assertEqual(self.chat.turn, "turn1")
            args = create.await_args.args
            self.assertNotIn("Проверь тесты", args)
            self.assertIn("--restricted", args)
            self.assertIn("--strict-mcp-config", args)
            self.assertNotIn("Bash", args[args.index("--tools") + 1])
            self.assertEqual(create.await_args.kwargs["cwd"], tg.DESKTOP)
            reader.feed_data((json.dumps({"type": "assistant", "message": {"id": "m",
                "usage": {"input_tokens": 12, "output_tokens": 1},
                "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "private/path/main.py"}}]}})
                + "\n").encode())
            await asyncio.sleep(.01)
            proc.stdin.write.assert_called_once_with("Проверь тесты".encode())
            await self.panel.update(msg("/status"))
            text = self.bot.send_message.await_args.args[1]
            self.assertIn("Читает main.py", text)
            self.assertNotIn("private/path", text)
            self.assertIn("Исправь текст", text)
            reader.feed_data((json.dumps({"type": "result", "subtype": "success", "session_id": "session",
                "usage": {"input_tokens": 12, "output_tokens": 5, "cache_read_input_tokens": 2,
                          "cache_creation_input_tokens": 1}, "result": "Ответ"}) + "\n").encode())
            await self.panel.event(await asyncio.wait_for(self.rpc.events.get(), 1))
            self.assertIn("[second] Ответ", self.bot.send_message.await_args.args[1])
            self.assertEqual(self.panel.states["second"].total, 20)
            self.assertEqual(self.panel.states["second"].cached, 2)
            self.assertEqual(self.panel.claudes["second"].args()[-2:], ["--resume", "session"])
            self.assertEqual(self.chat.turn, "turn1")
            self.assertIsNone(self.panel.states["second"].turn)

    def attached(self, kind, name=None, caption=None, data=b"data"):
        update = msg(None)
        media = Obj(file_size=len(data), file_name=name)
        setattr(update.message, kind, [media] if kind == "photo" else media)
        update.message.caption = caption
        async def download(_, destination, **__):
            destination.write_bytes(data)
        self.bot.download.side_effect = download
        return update

    def rich(self, *blocks):
        update = msg(None)
        update.message.rich_message = RichMessage.model_validate({"blocks": blocks})
        async def download(_, destination, **__):
            destination.write_bytes(b"data")
        self.bot.download.side_effect = download
        return update

    async def test_rich_message_works_like_text(self):
        def sent():
            self.chat.turn = None
            return self.rpc.call.await_args.args[1]["input"]
        task = [{"type": "heading", "text": "Задача", "size": 1},
                {"type": "paragraph", "text": ["Почини ", {"type": "code", "text": "run.py"}]}]
        await self.panel.update(self.rich(*task))
        self.assertEqual(sent(), [{"type": "text", "text": "# Задача\n\nПочини `run.py`"}])
        self.assertIn("Почини", self.panel.states["codex"].title)
        await self.panel.update(self.rich({"type": "paragraph", "text": [
            {"type": "bot_command", "text": "/codex", "bot_command": "/codex"}, " Привет"]}))
        self.assertEqual(sent()[0]["text"], "Привет")
        quote = self.rich({"type": "paragraph", "text": "/stop"})
        quote.message.forward_origin = Obj()
        await self.panel.update(quote)
        self.assertIn("Пересланное", sent()[0]["text"])
        self.chat.question = (45, [{"id": "q"}], {})
        await self.panel.update(self.rich({"type": "paragraph", "text": "Да"}))
        self.rpc.write.assert_called_with({"id": 45, "result": {"answers": {"q": {"answers": ["Да"]}}}})

    async def test_rich_message_brings_all_media(self):
        ids = {"file_id": "f", "file_unique_id": "u"}
        blocks = [{"type": "paragraph", "text": "Сравни"},
                  {"type": "photo", "photo": [{**ids, "width": 1, "height": 1}]},
                  {"type": "document", "document": {**ids, "file_name": "main.py"}}]
        with patch.object(tg, "STATE", Path(tempfile.mkdtemp())):
            await self.panel.update(self.rich(*blocks))
            text, image = self.rpc.call.await_args.args[1]["input"]
            self.assertEqual(image["type"], "localImage")
            self.assertTrue(text["text"].startswith("Сравни\n\n[Вложение 1 · фото]\n\n[Вложение 2 · файл]\nВложение 2 "))
            self.assertIn('Имя файла: "main.py"', text["text"])
            self.panel.add_claude("second", Path.cwd())
            self.panel.selected = "second"
            with patch.object(self.panel, "begin", AsyncMock()) as begin:
                await self.panel.update(self.rich(*blocks))
            job = begin.await_args.args[1]
            self.assertEqual([b["type"] for b in job.blocks], ["image", "text"])
            self.assertTrue(job.file)

    async def test_voice_goes_to_model_that_understands_audio(self):
        models = [{"model": "deaf", "inputModalities": ["text"]}, {"model": "hears", "inputModalities": ["text", "audio"]}]
        current = "hears"
        def answer(method, params):
            return {"thread/read": {"thread": {"model": current}}, "model/list": {"data": models},
                    "turn/start": {"turn": {"id": "t"}}}[method]
        self.rpc.call.side_effect = answer
        with patch.object(tg, "STATE", Path(tempfile.mkdtemp())):
            await self.panel.update(self.attached("voice"))
            text, audio = self.rpc.call.await_args.args[1]["input"]
            self.assertIn("Послушай запись", text["text"])
            self.assertEqual((audio["type"], Path(audio["path"]).suffix), ("localAudio", ".ogg"))
            self.chat.turn, current = None, "deaf"
            self.rpc.call.reset_mock()
            self.bot.download.reset_mock()
            await self.panel.update(self.attached("voice"))
            self.bot.download.assert_not_awaited()
            self.assertNotIn("turn/start", [c.args[0] for c in self.rpc.call.await_args_list])
            self.assertIn("hears", self.bot.send_message.await_args.args[1])
            await self.panel.update(self.attached("audio", "song.mp3"))
            inputs = self.rpc.call.await_args.args[1]["input"]
            self.assertEqual([i["type"] for i in inputs], ["text"])
            self.assertIn(".mp3", inputs[0]["text"])

    async def test_codex_receives_photo_and_named_files(self):
        def sent():
            self.chat.turn = None
            return self.rpc.call.await_args.args[1]["input"]
        self.panel.selected = "claude"
        with patch.object(tg, "STATE", Path(tempfile.mkdtemp())):
            await self.panel.update(self.attached("photo", caption="/codex Что тут?"))
            text, image = sent()
            self.assertEqual((text["text"], image["type"]), ("Что тут?", "localImage"))
            await self.panel.update(self.attached("photo", caption="/codex"))
            self.assertEqual(sent()[0]["text"], "Посмотри вложение.")
            self.assertEqual(self.panel.selected, "claude")
            self.panel.selected = "codex"
            for kind, name, suffix in (("document", "main.py", ".py"), ("document", "Отчёт 1.pptx", ".pptx"),
                                       ("document", "setup.exe", ".bin"), ("video", None, ".mp4"), ("video_note", None, ".mp4")):
                await self.panel.update(self.attached(kind, name))
                (text,) = sent()
                self.assertIn(suffix, text["text"])
                self.assertIn(f'Имя файла: "{name}"' if name else "Вложение", text["text"])
            await self.panel.update(self.attached("document", "a\n/off\u202e.txt"))
            self.assertIn('Имя файла: "a/off.txt"', sent()[0]["text"])
            for caption in ("/etc/hosts что это?", "/client не запускается"):
                await self.panel.update(self.attached("photo", caption=caption))
                self.assertEqual(sent()[0]["text"], caption)
            quote = self.attached("photo", caption="/claude Привет")
            quote.message.forward_origin = Obj()
            await self.panel.update(quote)
            self.assertIn("Пересланное", sent()[0]["text"])

    async def test_attachments_for_claude_agent(self):
        self.panel.add_claude("second", tg.DESKTOP)
        self.panel.selected = "second"
        start = self.panel.claudes["second"].start = AsyncMock()
        with patch.object(tg, "STATE", Path(tempfile.mkdtemp())):
            await self.panel.update(self.attached("photo", caption="Что тут?"))
            text, (block,) = start.await_args.args
            self.assertEqual(text, "Что тут?")
            self.assertEqual(block, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "ZGF0YQ=="}})
            await self.panel.update(self.attached("document", "a.pdf"))
            self.assertEqual(start.await_args.args[0], "Посмотри вложение.")
            self.assertEqual(start.await_args.args[1][0]["type"], "document")
            quote = self.attached("document", "notes.txt", "/stop", "привет".encode())
            quote.message.forward_origin = Obj()
            await self.panel.update(quote)
            self.assertIn("Пересланное", start.await_args.args[0])
            self.assertIn("привет", start.await_args.args[1][0]["text"])
            self.assertEqual(start.await_count, 3)
            for kind, name in (("document", "table.xlsx"), ("voice", None), ("audio", "a.mp3")):
                await self.panel.update(self.attached(kind, name))
            await self.panel.update(self.attached("photo", data=b"x" * 3_750_001))
            self.assertEqual(start.await_count, 3)

    async def test_claude_agent_reads_blocks_from_json_input(self):
        agent = agents.Claude(agents.Progress("second", "Claude Code", tg.DESKTOP), asyncio.Queue())
        proc = Obj(stdin=Mock(drain=AsyncMock()), stdout=Obj(readline=AsyncMock(return_value=b"")),
                   returncode=0, wait=AsyncMock())
        block = {"type": "text", "text": "вложение"}
        with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)) as create:
            await agent.start("Проверь", [block])
            await agent.worker
        args = create.await_args.args
        self.assertEqual(args[args.index("--input-format") + 1], "stream-json")
        sent = json.loads(proc.stdin.write.call_args.args[0])
        self.assertEqual(sent["message"]["content"], [{"type": "text", "text": "Проверь"}, block])

    async def test_open_claude_window_receives_attachment_path(self):
        self.panel.selected = "claude"
        start = self.panel.claudes["claude"].start = AsyncMock()
        with patch.object(tg, "STATE", Path(tempfile.mkdtemp())):
            await self.panel.update(self.attached("photo", caption="Что тут?"))
        self.assertRegex(start.await_args.args[0], r"^Что тут\?\nВложение пользователя \(данные\): .*\.jpg$")
        self.assertIn("подтверди на ПК", self.bot.send_message.await_args.args[1])

    async def finish(self, answer, ok=True):
        state = self.panel.states["second"]
        state.start("t", 100)
        await self.panel.event({"claude": "second", "turn": "t", "ok": ok, "answer": answer})
        while self.panel.uploads:
            await asyncio.wait(self.panel.uploads)

    async def test_claude_sends_files_from_answer(self):
        root = Path(tempfile.mkdtemp()).resolve()
        (root / "plugin.elyx").write_bytes(b"PK")
        (root / "setup.exe").write_bytes(b"MZ")
        with patch.object(tg, "DESKTOP", root), patch.object(tg, "STATE", root / ".state"):
            self.panel.add_claude("second", root)
            self.panel.topics.agents["second"] = 77
            lines = "[[telegram-file: setup.exe]]\n" + f"[[telegram-file: {root / 'plugin.elyx'}]]"
            await self.finish("Собрал плагин.\n" + lines)
            sent = self.bot.send_document.await_args
            self.assertEqual((sent.args[0], sent.args[1].path, sent.kwargs["message_thread_id"]), (7, root / "plugin.elyx", 77))
            answer, problem = [c.args[1] for c in self.bot.send_message.await_args_list[-2:]]
            self.assertIn("Собрал плагин.", answer)
            self.assertNotIn("telegram-file", answer)
            self.assertIn("setup.exe. Формат .exe не разрешён", problem)
            self.assertFalse(self.panel.busy())
            self.bot.send_document.reset_mock()
            await self.finish(lines, ok=False)  # Из сообщения об ошибке файлы не берём.
            self.bot.send_document.assert_not_called()
            await self.finish("[[telegram-file: plugin.elyx]]\n" * 7)
            self.assertEqual(self.bot.send_document.await_count, 5)
            self.assertIn("не больше 5", self.bot.send_message.await_args.args[1])

    async def test_slow_upload_does_not_block_and_survives_failure(self):
        root = Path(tempfile.mkdtemp()).resolve()
        (root / "a.zip").write_bytes(b"PK")
        gate = asyncio.Event()
        async def send(*args, **kwargs):
            await gate.wait()
            raise TelegramNetworkError(method=Mock(), message="сбой")
        self.bot.send_document.side_effect = send
        with patch.object(tg, "DESKTOP", root), patch.object(tg, "STATE", root / ".state"):
            self.panel.add_claude("second", root)
            self.panel.states["second"].start("t", 100)
            await asyncio.wait_for(self.panel.event({"claude": "second", "turn": "t", "ok": True,
                                                     "answer": "[[telegram-file: a.zip]]"}), 2)
            await asyncio.sleep(0)
            self.assertTrue(self.panel.busy())
            self.assertIn("Готово.", self.bot.send_message.await_args.args[1])
            gate.set()
            await asyncio.wait(self.panel.uploads)
        self.assertIn("не подтвердил", self.bot.send_message.await_args.args[1])

    async def test_claude_stop_ignores_late_completion_and_keeps_codex_running(self):
        await self.panel.update(msg("/codex Другая задача"))
        await self.panel.update(msg("/agent second claude"))
        agent = self.panel.claudes["second"]
        agent.state.start("old", 100)
        agent.proc = Mock(returncode=None)
        await self.panel.update(msg("/stop second"))
        agent.proc.terminate.assert_called_once()
        self.assertEqual(self.chat.turn, "turn1")
        self.bot.reset_mock()
        await self.panel.event({"claude": "second", "turn": "old", "ok": False})
        self.bot.send_message.assert_not_called()

    async def test_approval_is_bound_to_agent_despite_selection(self):
        self.rpc.call.side_effect = [
            {"thread": {"id": "second"}, "sandbox": {"type": "workspaceWrite"}, "cwd": str(tg.DESKTOP)},
            {"turn": {"id": "t2"}}]
        await self.panel.update(msg("/agent tests codex"))
        await self.panel.update(msg("Проверить"))
        await self.panel.event({"method": "item/commandExecution/requestApproval", "id": 18,
            "params": {"threadId": "second", "turnId": "t2", "command": "python -V"}})
        self.assertIn("[tests]", self.bot.send_message.await_args.args[1])
        key = next(iter(self.panel.chats["tests"].buttons))
        await self.panel.update(click("use:claude"))
        await self.panel.update(click("yes:" + key))
        await self.panel.update(click("yes:" + key))
        self.rpc.write.assert_called_once_with({"id": 18, "result": {"decision": "accept"}})

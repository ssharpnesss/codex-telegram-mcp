import re
import unittest
from pathlib import Path

from aiogram.types import RichMessage

import agent_icons
import build_setup
import install
import markdown_text
import telegram_bridge as tg


def styled(source, **options):
    """Части сообщения и размеченные фрагменты в них."""
    texts, found = [], []
    for text, entities in tg.chunks(source, **options):
        raw = text.encode("utf-16-le")
        texts.append(text)
        for e in entities:
            found.append((e.type, raw[2*e.offset:2*(e.offset+e.length)].decode("utf-16-le"), e.language or e.url))
    return texts, found


class MarkdownTests(unittest.TestCase):
    def test_code_and_styles_after_emoji(self):
        texts, found = styled("🪙🪙 **Готово**: `run.py`, *важно*, ~~старое~~\n\n```python\nif a < b:\n    print('*')\n```\nКонец")
        self.assertEqual(texts, ["🪙🪙 Готово: run.py, важно, старое\n\nif a < b:\n    print('*')\nКонец"])
        self.assertEqual(found, [("bold", "Готово", None), ("code", "run.py", None), ("italic", "важно", None),
                                 ("strikethrough", "старое", None), ("pre", "if a < b:\n    print('*')", "python")])

    def test_headings_lists_and_spacing_are_kept(self):
        texts, found = styled("## Итог\nДва шага:\n1. Первый\n   - внутри\n2. Второй\n\n- [ ] пункт\n\nКонец\nстроки")
        self.assertEqual(texts, ["Итог\nДва шага:\n1. Первый\n  • внутри\n2. Второй\n\n• [ ] пункт\n\nКонец\nстроки"])
        self.assertEqual(found, [("bold", "Итог", None)])

    def test_table_is_monospaced(self):
        table = "| a | b |\n|---|---|\n| 1 | **2** |"
        self.assertEqual(styled("До\n\n" + table + "\n\nПосле"), (["До\n\n" + table + "\n\nПосле"], [("pre", table, None)]))

    def test_plain_text_and_windows_paths_are_not_changed(self):
        for text in (r"Файл C:\Users\me\.codex\_tmp\-a и E:\Code", "/effort low | high | default", "2 * 3 * 4, snake_case_name",
                     "[INFO]: started", "Файл __init__.py изменён", "src/*.py, test/*.py", "src/**/*.py и test/**/*.py",
                     r"C:\dir\*.py и C:\b\*.txt", r"\*не курсив\*", "<b>не тег</b> <tg-button>x</tg-button>", "[test] Начал задачу в my_project_x."):
            self.assertEqual(styled(text), ([text], []))

    def test_bold_paths_and_old_line_endings(self):
        self.assertEqual(styled("**.env**, **/status**, **src/**\r\rдальше\rконец"),
                         ([".env, /status, src/\n\nдальше\nконец"],
                          [("bold", ".env", None), ("bold", "/status", None), ("bold", "src/", None)]))

    def test_blank_part_is_not_sent(self):
        self.assertEqual(styled("```\na" + " " * 9000 + "б\n```")[0], ["a" + " " * 3999, " " * 1001 + "б"])

    def test_only_web_links_become_links(self):
        texts, found = styled("[сайт](https://example.org/a) [a b.py:12](C:/x/a%20b.py:12) [код](E:/Code/x.py) "
                              "[порт](http://localhost:3000) ![фото](https://example.org/p.png)")
        self.assertEqual(texts, ["сайт a b.py:12 код (E:/Code/x.py) порт (http://localhost:3000) фото"])
        self.assertEqual(found, [("text_link", "сайт", "https://example.org/a"),
                                 ("text_link", "фото", "https://example.org/p.png")])

    def test_code_is_never_inside_another_entity(self):
        self.assertEqual(styled("**до `код` после**")[1], [("bold", "до ", None), ("code", "код", None), ("bold", " после", None)])
        self.assertEqual(styled("> цитата `код`\n> **ещё**")[1], [("blockquote", "цитата код\nещё", None), ("bold", "ещё", None)])
        self.assertEqual(styled("[`a.py`](https://example.org)")[1], [("text_link", "a.py", "https://example.org")])

    def test_length_is_counted_in_utf16_units(self):
        source = "🪙" * 5000 + "\n" + "Д" * 5000
        texts, _ = styled(source)
        self.assertTrue(all(agent_icons.utf16(t) <= 4000 for t in texts))
        self.assertEqual("".join(texts), source.replace("\n", ""))

    def test_split_code_keeps_format_and_indent(self):
        code = "\n".join(f"    строка {i}" for i in range(600))
        texts, found = styled("```py\n" + code + "\n```")
        self.assertGreater(len(texts), 1)
        self.assertEqual("\n".join(texts), code)
        self.assertEqual([(kind, text.strip("\n"), lang) for kind, text, lang in found], [("pre", t, "py") for t in texts])

    def test_label_does_not_break_first_line(self):
        self.assertEqual(styled("# Итог\nтекст", label="[test] "), (["[test] Итог\nтекст"], [("bold", "Итог", None)]))

    def test_markup_cannot_hide_secret(self):
        for source in ("**API_KEY**=hidden-value", "sk-**abcdefgh**ijklmnopqrst"):
            texts, found = styled(source)
            self.assertEqual((texts, found), (["[скрыто]"], []))


def rich(*blocks):
    return markdown_text.from_rich(RichMessage.model_validate({"blocks": blocks}))


def par(text):
    return {"type": "paragraph", "text": text}


class RichTests(unittest.TestCase):
    def test_inline_styles_links_and_buttons(self):
        text, media = rich(par([
            "Проверь ", {"type": "bold", "text": ["очень ", {"type": "italic", "text": "важный"}, " "]},
            {"type": "code", "text": "run.py"}, " ", {"type": "url", "text": "сайт", "url": "https://example.org/"}, " ",
            {"type": "url", "text": "https://t.me/", "url": "https://t.me/"}, " ",
            {"type": "mathematical_expression", "expression": "x^2"}, " ",
            {"type": "custom_emoji", "custom_emoji_id": "1", "alternative_text": "👍"}, " ",
            {"type": "mention", "text": "@durov", "username": "durov"}, {"type": "anchor", "name": "a"}, " ",
            {"type": "button", "button": {"text": "Открыть", "url": "https://t.me/a"}}]))
        self.assertEqual(text, "Проверь **очень *важный*** `run.py` [сайт](https://example.org/) https://t.me/ $x^2$ 👍 "
                               "@durov [Открыть](https://t.me/a)")
        self.assertEqual(media, [])

    def test_blocks_become_markdown(self):
        text, _ = rich(
            {"type": "heading", "text": "Итог", "size": 2},
            {"type": "list", "items": [
                {"label": "1.", "value": 1, "blocks": [par("Первый"), {"type": "list", "items": [
                    {"label": "•", "blocks": [par("внутри")]}]}]},
                {"label": "•", "has_checkbox": True, "is_checked": True, "blocks": [par("готово")]},
                {"label": "•", "has_checkbox": True, "blocks": [par("нет")]}]},
            {"type": "pre", "text": "a = '```'", "language": "python"},
            {"type": "blockquote", "blocks": [par("раз"), par("два")], "credit": "Автор"},
            {"type": "divider"},
            {"type": "mathematical_expression", "expression": "E = mc^2"},
            {"type": "details", "summary": "Ещё", "blocks": [par("скрыто")]},
            {"type": "footer", "text": "подвал"})
        self.assertEqual(text, "## Итог\n\n1. Первый\n   - внутри\n- [x] готово\n- [ ] нет\n\n"
                               "````python\na = '```'\n````\n\n> раз\n>\n> два\n> — Автор\n\n---\n\n$$\nE = mc^2\n$$\n\n"
                               "**Ещё**\n\nскрыто\n\nподвал")

    def test_merged_cells_do_not_shift_columns(self):
        def cell(text, **options):
            return {"text": text, "align": "left", "valign": "top", **options}
        text, _ = rich({"type": "table", "caption": "Цены", "cells": [
            [cell("a", is_header=True), cell("b", is_header=True), cell("c", is_header=True)],
            [cell("1", rowspan=2), cell("2|3", colspan=2)], [cell("4"), cell("5")], [cell("6")]]})
        self.assertEqual(text, "Цены\n\n| a | b | c |\n|---|---|---|\n| 1 | 2\\|3 |  |\n|  | 4 | 5 |\n| 6 |  |  |")

    def test_media_keep_place_and_are_limited(self):
        photo = {"type": "photo", "caption": {"text": "Схема"}, "photo": [
            {"file_id": size, "file_unique_id": size, "width": 1, "height": 1} for size in ("small", "big")]}
        text, media = rich(par("До"), photo, {"type": "collage", "blocks": [photo] * 11})
        self.assertTrue(text.startswith("До\n\n[Вложение 1 · фото]\nСхема"))
        self.assertIn("[Вложение 12 · фото, бот не загрузил]", text)
        self.assertEqual([(kind, file.file_id) for kind, file in media], [("photo", "big")] * 10)


class RichAnswerTests(unittest.TestCase):
    def back(self, source, **options):
        """Собирает ответ и читает его обратно тем же кодом, что и входящие."""
        message = next(tg.rich_versions(source, **options), None)
        if message is None:
            return None
        data = message.model_dump(mode="json", exclude_none=True)
        def label(blocks):  # Метки пунктов Telegram добавляет сам.
            for block in blocks:
                for item in block.get("items", []):
                    item["label"] = f"{item['value']}." if "value" in item else "•"
                    label(item["blocks"])
                label(block.get("blocks", []))
        label(data["blocks"])
        return rich(*data["blocks"])[0]

    def test_structure_survives_round_trip(self):
        source = ("## Итог\n\n1. Первый **важный**\n   - внутри `a.py`\n2. Второй\n\n- [x] готово\n- [ ] нет\n\n"
                  "| Имя | Цена |\n|---|---|\n| [сайт](https://example.org/) | ~~5~~ |\n\n```python\nif a:\n    b()\n```\n\n"
                  "> цитата *тут*\n\n---\n\n$$\nE = mc^2\n$$\n\nКонец")
        self.assertEqual(self.back(source), source)

    def test_simple_text_stays_ordinary(self):
        for text in ("Готово.", "**Готово**: `run.py`\nвторая строка", "src/*.py и $HOME, $PATH", "[INFO]: started", ""):
            self.assertIsNone(self.back(text))

    def test_code_names_html_and_local_links_are_not_markup(self):
        self.assertEqual(self.back("- __init__.py и $HOME/$PATH\n- <tg-button>x</tg-button>\n- [a.py](E:/Code/a.py) [b](C:/x.py)"
                                   "\n- ![фото](https://example.org/p.png)"),
                         "- __init__.py и $HOME/$PATH\n- <tg-button>x</tg-button>\n- a.py b (C:/x.py)"
                         "\n- [фото](https://example.org/p.png)")

    def test_label_and_logo_lead_the_answer(self):
        self.assertEqual(self.back("# Итог", label="[test] ", claude=True), "# ✨ [test] Итог")
        self.assertEqual(self.back("- a", label="[test] "), "[test] \n\n- a")
        self.assertEqual(len(list(tg.rich_versions("- a", claude=True))), 2)

    def test_formula_styles_and_column_alignment(self):
        blocks, _ = markdown_text.to_rich("\\[x^2\\]\n\n```math\ny\n```\n\n|a|b|\n|:-:|--:|\n|1||")
        self.assertEqual([b.get("expression") for b in blocks], ["x^2", "y", None])
        self.assertEqual([c["align"] for c in blocks[2]["cells"][1]], ["center", "right"])

    def test_numbered_list_has_number_type(self):
        # Без type Telegram принимает value, но показывает маркеры.
        blocks, _ = markdown_text.to_rich("3. a\n4. b\n\n- c")
        self.assertEqual([(i.get("value"), i.get("type")) for b in blocks for i in b["items"]], [(3, "1"), (4, "1"), (None, None)])

    def test_secret_split_by_markup_is_not_sent_as_rich(self):
        for source in ("- **API_KEY**=hidden-value", "|a|\n|---|\n|sk-**abcdefgh**ijklmnopqrst|"):
            self.assertIsNone(self.back(source))
        self.assertNotIn("hidden", self.back("- API_KEY=hidden-value"))


class PackageTests(unittest.TestCase):
    def test_every_module_is_installed_and_bundled(self):
        local = {p.name for p in Path().glob("*.py") if not p.name.startswith("test_")} - {"install.py", "build_setup.py"}
        self.assertEqual(set(install.MODULES), local)
        self.assertEqual(set(build_setup.FILES), local | {"install.py"})

    def test_release_version_is_the_same_everywhere(self):
        server = re.search(r'version="([\d.]+)"', Path("telegram_mcp.py").read_text("utf-8"))[1]
        setup = Path("Setup.cs").read_text("utf-8")
        self.assertIn(f'AssemblyVersion("{server}.0")', setup)
        self.assertIn(f'Codex Telegram MCP  {server.rpartition(".")[0]}"', setup)

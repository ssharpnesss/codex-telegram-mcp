"""Ответы агентов в Markdown как разметка или rich-сообщения Telegram. Входящие rich-сообщения как Markdown для агентов."""
import re
from urllib.parse import unquote, urlsplit

from aiogram.types import MessageEntity
from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

from agent_icons import utf16

# Маски вроде src/*.py и знаки после обратной черты в путях Windows остаются как есть.
LITERAL = re.compile(r"\\[*_~`\[\]!<&]|(?<=[/\\])(?:\*(?!\*)|\*\*(?=[/\\]))")


def literal(state, silent):
    found = LITERAL.match(state.src, state.pos)
    if not found or found.end() > state.posMax:
        return False
    if not silent:
        state.pending += found[0]
    state.pos = found.end()
    return True


# HTML выключен в js-default. Правило reference отключено, иначе строка «[INFO]: started» пропала бы из ответа.
PARSER = MarkdownIt("js-default").disable("reference")
PARSER.inline.ruler.at("escape", literal)
STYLES = {"strong": "bold", "em": "italic", "s": "strikethrough", "heading": "bold"}
# С такими блоками ответ уходит как rich-сообщение. Для простого текста хватает обычного.
STRUCTURE = {"heading", "table", "bullet_list", "ordered_list", "blockquote", "fence", "code_block", "hr"}
FORMULA = re.compile(r"\s*(?:\$\$(.+)\$\$|\\\[(.+)\\\])\s*", re.S)
CHECKBOX = re.compile(r"\[([ xX])\]\s+")
MAX_MEDIA = 10  # В rich-сообщении бывает до 50 вложений. Остальные отмечаем в тексте, но не загружаем.
WRAPS = {"bold": ("**", "**"), "italic": ("*", "*"), "strikethrough": ("~~", "~~"), "code": ("`", "`"),
         "marked": ("==", "=="), "spoiler": ("||", "||"), "underline": ("<u>", "</u>"),
         "subscript": ("<sub>", "</sub>"), "superscript": ("<sup>", "</sup>")}
# Тип блока, поле с файлом, вид для загрузки и подпись в тексте.
MEDIA = {"photo": ("photo", "photo", "фото"), "video": ("video", "video", "видео"),
         "animation": ("animation", "video", "анимация"), "audio": ("audio", "file", "аудио"),
         "voice_note": ("voice_note", "voice", "голосовое"), "document": ("document", "file", "файл")}


def web(href):
    # Адрес без точки в имени узла Telegram не принимает. Пути к файлам остаются текстом.
    return href.startswith(("http://", "https://")) and "." in urlsplit(href).netloc


class Renderer:
    def __init__(self, source):
        self.lines = source.split("\n")
        self.text, self.marks = "", []
        self.styles, self.link, self.quote = [], None, None
        self.depth, self.fresh = 0, True
        table = False
        for token in PARSER.parse(source):
            if token.type == "table_open":
                self.block(token)
                self.add("\n".join(self.lines[token.map[0]:token.map[1]]).strip(), "pre")
            table = token.type != "table_close" and (table or token.type == "table_open")
            if not table:
                self.token(token)

    def mark(self, kind, start, **extra):
        if start < len(self.text):
            self.marks.append((start, len(self.text), kind, extra))

    def add(self, text, kind=None, **extra):
        # Telegram не допускает код внутри другой разметки, поэтому стиль вокруг кода прерывается.
        code = kind and self.link is None and self.quote is None
        if code:
            self.pause()
        start = len(self.text)
        self.text += text
        if code:
            self.mark(kind, start, **extra)
            self.styles = [(style, len(self.text)) for style, _ in self.styles]

    def pause(self):
        for style, start in self.styles:
            self.mark(style, start)

    def block(self, token):
        # Пустые строки между блоками остаются как в исходном тексте.
        if not self.fresh:
            line = token.map[0]
            self.text += "\n" if self.lines[line - 1].strip(" \t>") else "\n\n"
            self.text += "  " * self.depth
        self.fresh = False

    def token(self, token):
        name, _, side = token.type.rpartition("_")
        if token.type == "inline":
            for child in token.children:
                self.inline(child)
        elif token.type in ("fence", "code_block"):
            self.block(token)
            self.add(token.content.rstrip("\n"), "pre", language=(token.info.split() or [None])[0])
        elif token.type == "hr":
            self.block(token)
            self.text += "———"
        elif side == "open" and name in ("paragraph", "heading"):
            self.block(token)
            if name == "heading":
                self.styles.append((name, len(self.text)))
        elif token.type == "heading_close":
            self.mark("bold", self.styles.pop()[1])
        elif side == "open" and name == "list_item":
            self.block(token)
            self.text += (token.info + token.markup if token.info else "•") + " "
            self.fresh = True
            self.depth += 1
        elif token.type == "list_item_close":
            self.fresh = False
            self.depth -= 1
        elif token.type == "blockquote_open" and self.quote is None:
            self.block(token)
            self.fresh = True
            self.quote = (len(self.text), token.level)
        elif token.type == "blockquote_close" and self.quote[1] == token.level:
            self.mark("blockquote", self.quote[0])
            self.quote, self.fresh = None, False

    def inline(self, token):
        name, _, side = token.type.rpartition("_")
        if token.type == "text":
            self.text += token.content
        elif token.type in ("softbreak", "hardbreak"):
            self.text += "\n" + "  " * self.depth
        elif token.type == "code_inline":
            self.add(token.content, "code")
        elif token.type == "image":
            start = len(self.text)
            self.text += token.content
            if self.link is None:
                self.href(start, token.attrs["src"])
        elif token.type == "link_open":
            self.link = (len(self.text), token.attrs["href"])
        elif token.type == "link_close":
            (start, href), self.link = self.link, None
            self.href(start, href)
        elif token.markup == "__":  # Имя __init__.py важнее редкой записи жирного текста.
            self.text += token.markup
        elif side == "open":
            self.styles.append((name, len(self.text)))
        elif side == "close":
            style, start = self.styles.pop()
            self.mark(style, start)

    def href(self, start, href):
        if web(href) and self.quote is None:
            if start == len(self.text):
                self.text += href
            self.mark("text_link", start, url=href)
        elif self.text[start:] not in (target := unquote(href)) or start == len(self.text):
            self.text += f" ({target})"


def render(source):
    result = Renderer(re.sub(r"\r\n?", "\n", source))
    marks = [(a, b, STYLES.get(kind, kind), extra) for a, b, kind, extra in result.marks]
    return result.text, sorted(marks, key=lambda m: (m[0], -m[1]))


def split(text, marks, limit):
    """Режет текст на сообщения. Telegram считает длину и смещения в единицах UTF-16."""
    start = 0
    while text[start:].strip():
        end = min(len(text), start + limit)
        while (extra := utf16(text[start:end]) - limit) > 0:
            end -= (extra + 1) // 2
        if end < len(text):
            end = max(text.rfind("\n", start + (end - start) // 3, end), 0) or end
        part = text[start:end]
        entities = []
        for a, b, kind, options in marks:
            a, b = max(a, start), min(b, end)
            if a < b:
                entities.append(MessageEntity(type=kind, offset=utf16(text[start:a]), length=utf16(text[a:b]), **options))
        if part.strip():
            yield part, entities
        start = end
        while text.startswith("\n", start):
            start += 1


class RichWriter:
    """Собирает блоки rich-сообщения. Готовый Markdown в Telegram не передаём: там в ответе агента сработали бы
    HTML, знаки доллара и загрузка картинок по ссылкам."""

    def __init__(self, source):
        tree = SyntaxTreeNode(PARSER.parse(source))
        self.special = any(node.type in STRUCTURE for node in tree.walk())
        self.plain = ""
        self.blocks = self.many(tree.children)

    def many(self, nodes):
        return [self.block(node) for node in nodes]

    def leaf(self, text):
        self.plain += text
        return text

    def block(self, node):
        self.plain += "\n"
        kind = node.type
        if kind == "heading":
            return {"type": "heading", "size": int(node.tag[1]), "text": self.text(node)}
        if kind == "fence" and node.info.strip() == "math":
            return self.formula(node.content)
        if kind in ("fence", "code_block"):
            language = {"language": node.info.split()[0]} if node.info.split() else {}
            return {"type": "pre", "text": self.leaf(node.content.rstrip("\n")), **language}
        if kind == "hr":
            return {"type": "divider"}
        if kind == "blockquote":
            return {"type": "blockquote", "blocks": self.many(node.children)}
        if kind in ("bullet_list", "ordered_list"):
            return {"type": "list", "items": [self.item(item) for item in node.children]}
        if kind == "table":
            rows = [row for part in node.children for row in part.children]
            return {"type": "table", "is_bordered": True, "cells": [[self.cell(c) for c in row.children] for row in rows]}
        if node.children and (found := FORMULA.fullmatch(node.children[0].content)):
            self.special = True
            return self.formula(found[1] or found[2])
        return {"type": "paragraph", "text": self.text(node)}

    def formula(self, source):
        return {"type": "mathematical_expression", "expression": self.leaf(source.strip())}

    def item(self, node):
        item = {"blocks": self.many(node.children) or [{"type": "paragraph", "text": ""}]}
        if node.info:
            item.update(value=int(node.info), type="1")  # Без type Telegram покажет маркеры.
        first = item["blocks"][0]
        words = first.get("text")
        if first["type"] == "paragraph" and words and isinstance(words[0], str) and (box := CHECKBOX.match(words[0])):
            first["text"] = [words[0][box.end():], *words[1:]]
            item["has_checkbox"] = True
            if box[1] != " ":
                item["is_checked"] = True
        return item

    def cell(self, node):
        self.plain += "\n"
        align = str(node.attrs.get("style", "")).rpartition(":")[2] or "left"
        cell = {"align": align, "valign": "middle", "text": self.text(node)}
        return {**cell, "is_header": True} if node.type == "th" else cell

    def text(self, node):
        return self.inline(node.children[0].children) if node.children else []

    def inline(self, nodes, linked=False):
        parts = []
        for node in nodes:
            start = len(self.plain)
            if node.type in ("softbreak", "hardbreak"):
                parts.append(self.leaf("\n"))
            elif node.type == "code_inline":
                parts.append({"type": "code", "text": self.leaf(node.content)})
            elif node.type == "image":
                text = [self.leaf(node.content)] if node.content else []
                parts += text if linked else self.href(text, start, node.attrs["src"])
            elif node.type == "link":
                parts += self.href(self.inline(node.children, True), start, node.attrs["href"])
            elif node.markup == "__":  # Имя __init__.py важнее редкой записи жирного текста.
                parts += [self.leaf("__"), *self.inline(node.children, linked), self.leaf("__")]
            elif node.type in ("strong", "em", "s"):
                parts.append({"type": STYLES[node.type], "text": self.inline(node.children, linked)})
            elif node.content:
                parts.append(self.leaf(node.content))
        # Соседние строки склеиваем, иначе флажок «[ ] » мог бы оказаться разрезан.
        joined = []
        for part in parts:
            if isinstance(part, str) and joined and isinstance(joined[-1], str):
                joined[-1] += part
            else:
                joined.append(part)
        return joined

    def href(self, text, start, href):
        if web(href):
            return [{"type": "url", "text": text or [self.leaf(href)], "url": href}]
        target = unquote(href)
        if not text or self.plain[start:] not in target:
            return [*text, self.leaf(f" ({target})")]
        return text


def to_rich(source):
    """Возвращает блоки rich-сообщения и их текст без разметки. Если хватит обычного сообщения, блоков нет."""
    writer = RichWriter(re.sub(r"\r\n?", "\n", source))
    return writer.blocks if writer.special else [], writer.plain


class RichReader:
    """Переводит RichMessage в Markdown. Вложения собирает парами (вид, файл) в порядке появления."""

    def __init__(self, message):
        self.media, self.count = [], 0
        self.text = self.blocks(message.blocks).strip()

    def blocks(self, blocks):
        return "\n\n".join(filter(None, map(self.block, blocks or [])))

    def inline(self, node):
        if node is None or isinstance(node, str):
            return node or ""
        if isinstance(node, (list, tuple)):
            return "".join(map(self.inline, node))
        if node.type == "custom_emoji":
            return node.alternative_text
        if node.type == "mathematical_expression":
            return f"${node.expression}$"
        if node.type == "button":
            return self.button(node.button)
        text = self.inline(getattr(node, "text", None))
        if node.type == "url" and text != node.url:
            return f"[{text}]({node.url})"
        core = text.strip()
        if core and node.type in WRAPS:  # Пробелы по краям оставляем снаружи, иначе это не Markdown.
            before, after = WRAPS[node.type]
            return text.replace(core, before + core + after, 1)
        return text

    def button(self, button):
        return f"[{self.inline(button.text)}]" + (f"({button.url})" if button.url else "")

    def caption(self, caption):
        return self.signed(self.inline(caption.text), caption.credit) if caption else ""

    def signed(self, text, credit):
        return "\n".join(filter(None, (text, f"— {self.inline(credit)}" if credit else "")))

    def block(self, block):
        kind = block.type
        if kind in MEDIA:
            return self.attachment(block)
        if kind == "heading":
            return "#" * block.size + " " + self.inline(block.text)
        if kind == "pre":
            code = self.inline(block.text).strip("\n")
            fence = "`" * max(3, *(len(run) + 1 for run in re.findall("`+", code)), 3)
            return f"{fence}{block.language or ''}\n{code}\n{fence}"
        if kind == "divider":
            return "---"
        if kind == "mathematical_expression":
            return f"$$\n{block.expression}\n$$"
        if kind == "list":
            return "\n".join(map(self.item, block.items))
        if kind in ("blockquote", "expandable_blockquote", "pullquote"):
            text = self.blocks(getattr(block, "blocks", None)) or self.inline(getattr(block, "text", None))
            return "\n".join(("> " + line).rstrip() for line in self.signed(text, block.credit).split("\n"))
        if kind in ("collage", "slideshow"):
            return "\n\n".join(filter(None, (self.blocks(block.blocks), self.caption(block.caption))))
        if kind == "table":
            return "\n\n".join(filter(None, (self.inline(block.caption), self.table(block.cells))))
        if kind == "details":
            return "\n\n".join(filter(None, (f"**{self.inline(block.summary)}**", self.blocks(block.blocks))))
        if kind == "map":
            place = f"[Карта · {block.location.latitude}, {block.location.longitude}]"
            return "\n".join(filter(None, (place, self.caption(block.caption))))
        if kind == "buttons":
            return " ".join(map(self.button, block.buttons))
        return self.inline(getattr(block, "text", None))  # Абзац и подвал. У якоря текста нет.

    def attachment(self, block):
        field, kind, title = MEDIA[block.type]
        file = getattr(block, field)
        self.count += 1
        if loaded := self.count <= MAX_MEDIA:
            self.media.append((kind, file[-1] if kind == "photo" else file))
        note = f"[Вложение {self.count} · {title}{'' if loaded else ', бот не загрузил'}]"
        return "\n".join(filter(None, (note, self.caption(block.caption))))

    def item(self, item):
        mark = "-"
        if item.has_checkbox:
            mark = "- [x]" if item.is_checked else "- [ ]"
        elif item.value is not None:
            mark = item.label.rstrip(".") + "."
        # Продолжение пункта и вложенный список сдвигаем под его текст.
        pad = "\n" + " " * (len(mark.split()[0]) + 1)
        return f"{mark} " + self.blocks(item.blocks).replace("\n\n", "\n").replace("\n", pad)

    def table(self, cells):
        rows, busy = [], {}  # busy хранит, сколько строк столбец ещё занят ячейкой сверху.
        for row in cells:
            line = []
            for cell in [*row, None]:
                while busy.get(len(line)):
                    busy[len(line)] -= 1
                    line.append("")
                if cell:
                    text = self.inline(cell.text).replace("|", "\\|").replace("\n", " ")
                    for number in range(cell.colspan or 1):
                        busy[len(line)] = (cell.rowspan or 1) - 1
                        line.append("" if number else text)
            rows.append(line)
        width = max(map(len, rows), default=0)
        lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
        return "\n".join([*lines[:1], "|" + "---|" * width, *lines[1:]]) if width else ""


def from_rich(message):
    """Возвращает текст rich-сообщения в Markdown и его вложения."""
    reader = RichReader(message)
    return reader.text, reader.media

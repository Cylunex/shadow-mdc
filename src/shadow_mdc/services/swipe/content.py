"""Typed browsing data shared by the TV library, swipe endpoints and HPP clients."""

import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, Field, field_validator

from ..playback import type_name_banned
from .host import Episode as Episode
from .host import Identifier


class Option(BaseModel):
    id: Identifier
    label: str = Field(min_length=1, max_length=200)


class Filter(Option):
    options: list[Option] = Field(max_length=500)
    multiple: bool = False


class Facets(BaseModel):
    filters: list[Filter] = Field(default_factory=list, max_length=32)
    sorts: list[Option] = Field(default_factory=list, max_length=100)


class Subcategory(Option, Facets):
    pass


class Category(Subcategory):
    children: list[Subcategory] = Field(default_factory=list, max_length=500)


class Person(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: str = Field(default="", max_length=200)


class Author(BaseModel):
    id: Identifier
    name: str = Field(min_length=1, max_length=200)


class Metadata(BaseModel):
    tags: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=64)
    people: list[Person] = Field(default_factory=list, max_length=100)
    author: Author | None = None
    year: int | None = Field(default=None, ge=1, le=9999)
    score: float | None = Field(default=None, ge=0, le=10)
    badge: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=10000)
    publishedAt: int | None = None
    type: str = Field(default="other", max_length=48)

    @field_validator("people", mode="before")
    @classmethod
    def normalize_people(cls, value: object) -> object:
        if isinstance(value, list):
            return [{"name": x} if isinstance(x, str) else x for x in value]
        return value

    def excluded(self) -> bool:
        return any(type_name_banned(t) for t in [*self.tags, self.badge, *(p.name for p in self.people)])


def names(text: str) -> list[str]:
    return list(
        dict.fromkeys(
            x.strip()[:100]
            for x in re.split("[,\uff0c、/|;\uff1b]", text)
            if x.strip() and not type_name_banned(x)
        )
    )[:32]


class Card(Metadata):
    id: str
    title: str
    ticket: str
    season: int | None = Field(default=None, ge=0)
    recovery: str | None = None
    cover: str | None
    duration: int | str | None = None
    views: str | None = None
    site: str = ""
    siteName: str = ""
    kind: Literal["video", "article"] = "video"


class Page(BaseModel):
    items: list[Card]
    nextCursor: str | None


class Section(BaseModel):
    id: Identifier
    title: str = Field(default="", max_length=200)
    layout: Literal["row", "banner", "list", "grid"] = "row"
    imageAspect: Literal["portrait", "landscape"] = "portrait"
    more: bool = False
    items: list[Card]


class Home(BaseModel):
    items: list[Section]
    nextCursor: str | None


class Counts(BaseModel):
    episodeCount: int | None = Field(default=None, ge=0)
    totalEpisodes: int | None = Field(default=None, ge=0)


class Playlist(Counts):
    id: Identifier
    season: int | None = Field(default=None, ge=0)
    label: str | None = Field(default=None, max_length=128)
    nextCursor: str | None
    loaded: int
    complete: bool


class EpisodePage(BaseModel):
    episodes: list[Episode]
    playlist: Playlist


BlockType = Literal["text", "heading", "quote", "image"]


class Block(BaseModel):
    kind: BlockType
    text: str = ""
    image: str | None = None


class Detail(Card, Counts):
    episodes: list[Episode]
    playlists: list[Playlist] = Field(default_factory=list)
    related: list[Card] = Field(default_factory=list)
    blocks: list[Block] = Field(default_factory=list)
    linked: Card | None = None


class ArticleBody(HTMLParser):
    """Only emit data for native components. No untrusted HTML crosses the boundary."""

    _hidden: ClassVar = {"script", "style", "iframe", "form", "object", "svg", "math", "template", "noscript"}
    _breaks: ClassVar = {"br", "p", "div", "li", "section", "article", "blockquote", "h1", "h2", "h3", "h4"}

    def __init__(self, image: Callable[[str], str | None]) -> None:
        super().__init__()
        self.blocks: list[Block] = []
        self._image = image
        self._hidden_stack: list[str] = []
        self._kind: BlockType = "text"
        self._parts: list[str] = []
        self._images = 0

    def _flush(self) -> None:
        text = "".join(self._parts).strip()
        self._parts.clear()
        if text and len(self.blocks) < 400:
            self.blocks.append(Block(kind=self._kind, text=text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._hidden:
            self._hidden_stack.append(tag)
        if self._hidden_stack or len(self.blocks) >= 400:
            return
        if tag in self._breaks:
            self._flush()
            if tag.startswith("h"):
                self._kind = "heading"
            elif tag == "blockquote":
                self._kind = "quote"
        if tag == "img" and self._images < 40:
            values = dict(attrs)
            path = self._image(values.get("src") or "")
            if path:
                self._flush()
                self._images += 1
                self.blocks.append(Block(kind="image", text=(values.get("alt") or "")[:200], image=path))

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_stack:
            if self._hidden_stack[-1] == tag:
                self._hidden_stack.pop()
        elif tag in self._breaks:
            self._flush()
            self._kind = "text"

    def handle_data(self, data: str) -> None:
        if not self._hidden_stack:
            self._parts.append(data)

    def parse(self, value: str) -> list[Block]:
        self.feed(value)
        self.close()
        self._flush()
        return self.blocks

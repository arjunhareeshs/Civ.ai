"""A small, declarative description of a website (pages, links, forms, validation).

Used to drive the fake browser and the local mock HTTP site from JSON files, so tests and
demos can model ANY service without writing code for it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class FieldSpec(BaseModel):
    name: str
    label: str
    type: Literal["text", "select", "checkbox", "date", "tel", "number", "password", "file"] = "text"
    options: list[str] = Field(default_factory=list)
    required: bool = False
    pattern: str | None = None  # full-match regex on the submitted value
    error: str | None = None  # message shown when the pattern/required check fails


class FormSpec(BaseModel):
    fields: list[FieldSpec]
    submit: str  # button text
    next: str  # path after a valid submit


class LinkSpec(BaseModel):
    text: str
    to: str


class PageSpec(BaseModel):
    path: str
    title: str
    heading: str
    text: str = ""  # may contain {ref}
    links: list[LinkSpec] = Field(default_factory=list)
    form: FormSpec | None = None


class SiteSpec(BaseModel):
    name: str
    host: str  # e.g. "pension.example.gov.in"
    scheme: Literal["https", "http"] = "https"
    reference_prefix: str = "REF"
    pages: list[PageSpec]

    @classmethod
    def load(cls, path: Path) -> "SiteSpec":
        return cls.model_validate(json.loads(Path(path).read_text("utf-8")))

    @property
    def base(self) -> str:
        return f"{self.scheme}://{self.host}"

    def page(self, path: str) -> PageSpec | None:
        path = path or "/"
        return next((p for p in self.pages if p.path == path), None)

    def validate_form(self, form: FormSpec, values: dict[str, str]) -> list[str]:
        errors = []
        for f in form.fields:
            v = (values.get(f.name) or "").strip()
            if f.required and not v:
                errors.append(f.error or f"{f.label} is required")
            elif v and f.pattern and not re.fullmatch(f.pattern, v):
                errors.append(f.error or f"{f.label} is not valid")
            elif v and f.type == "select" and f.options and v not in f.options:
                errors.append(f"{f.label}: choose one of the options")
        return errors

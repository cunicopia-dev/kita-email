"""The RENDER stage: one template name -> subject, HTML body, text body.

A template is a directory with three files:

    templates/<name>/subject.txt   one line, plain text
    templates/<name>/body.html     extends "_layout.html", fills {% block content %}
    templates/<name>/body.txt      extends "_layout.txt", fills {% block content %}

Rules baked in:
- Both bodies, always. A missing body.txt is an error, not a fallback.
- Strict variables. A missing value raises; a magic-link email with an empty
  link is worse than no email.
- HTML is autoescaped; text and subject are not.
- The subject must be one line (no CR/LF): it goes into a mail header.

Search path: the product's KITA_EMAIL_TEMPLATE_DIR first, then the templates
shipped in this package. A product overrides a template by adding a directory
with the same name; it never edits the shipped ones.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import jinja2

from .config import PACKAGE_TEMPLATE_DIR

RESERVED_KEYS = ("brand", "email")


class TemplateError(ValueError):
    """The template is missing, broken, or was given incomplete data."""


@dataclass(frozen=True)
class RenderedEmail:
    template: str
    subject: str
    html: str
    text: str


def _search_path(template_dir: Optional[str]) -> List[str]:
    paths = []
    if template_dir:
        paths.append(str(Path(template_dir)))
    paths.append(str(PACKAGE_TEMPLATE_DIR))
    return paths


class Renderer:
    def __init__(self, template_dir: Optional[str] = None,
                 brand: Optional[Dict[str, Any]] = None):
        self.brand = dict(brand or {})
        loader = jinja2.FileSystemLoader(_search_path(template_dir))
        common = dict(loader=loader, undefined=jinja2.StrictUndefined,
                      keep_trailing_newline=False)
        self._html = jinja2.Environment(autoescape=True, **common)
        self._text = jinja2.Environment(autoescape=False, **common)

    def render(self, template: str, data: Dict[str, Any],
               to: str = "") -> RenderedEmail:
        if not template or "/" in template or template.startswith((".", "_")):
            raise TemplateError(f"bad template name: {template!r}")
        clash = [k for k in RESERVED_KEYS if k in data]
        if clash:
            raise TemplateError(f"data may not use reserved keys: {clash}")

        ctx = {**data, "brand": self.brand,
               "email": {"template": template, "to": to}}
        try:
            subject = self._text.get_template(f"{template}/subject.txt").render(ctx)
            html = self._html.get_template(f"{template}/body.html").render(ctx)
            text = self._text.get_template(f"{template}/body.txt").render(ctx)
        except jinja2.TemplateNotFound as e:
            raise TemplateError(f"template {template!r}: missing file {e.name}") from e
        except jinja2.UndefinedError as e:
            raise TemplateError(f"template {template!r}: {e.message}") from e
        except jinja2.TemplateError as e:
            raise TemplateError(f"template {template!r}: {e}") from e

        subject = subject.strip()
        if not subject:
            raise TemplateError(f"template {template!r}: empty subject")
        if "\n" in subject or "\r" in subject:
            raise TemplateError(f"template {template!r}: subject must be one line")
        return RenderedEmail(template=template, subject=subject,
                             html=html.strip() + "\n", text=text.strip() + "\n")

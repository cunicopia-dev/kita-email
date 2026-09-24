"""Rendering: subject + HTML + text, strict data, escaping, overrides."""
import pytest

from conftest import MAGIC, RECEIPT
from kita_email import Renderer, TemplateError

BRAND = {"name": "Acme", "url": "https://acme.example",
         "support_email": "support@acme.example", "postal_address": "1 Main St"}

SAMPLES = {
    "magic_link": MAGIC,
    "receipt": RECEIPT,
    "alert": {"title": "Disk almost full", "message": "Volume /data is at 91%."},
    "report_ready": {"report_name": "Q3 usage", "report_url": "https://acme.example/r/1"},
}


@pytest.fixture
def renderer():
    return Renderer(brand=BRAND)


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_every_shipped_template_renders_all_three_parts(renderer, name):
    r = renderer.render(name, SAMPLES[name], to="ada@example.com")
    assert r.subject and "\n" not in r.subject
    assert r.html.lstrip().startswith("<!doctype html>")
    assert "Acme" in r.html and "Acme" in r.text
    assert "support@acme.example" in r.html and "1 Main St" in r.text
    assert "<" not in r.text.replace("<ada", "")  # text body carries no markup


def test_magic_link_puts_the_link_in_both_bodies(renderer):
    r = renderer.render("magic_link", MAGIC)
    assert r.subject == "Your sign-in link for Acme"
    assert "https://acme.example/auth?token=t1&x=1" in r.text
    assert 'href="https://acme.example/auth?token=t1&amp;x=1"' in r.html
    assert "15 minutes" in r.text


def test_receipt_loops_items_and_skips_absent_optionals(renderer):
    r = renderer.render("receipt", RECEIPT)
    assert r.subject == "Acme receipt #1001"
    assert "Pro plan: $19.00" in r.text and "Extra seat: $5.00" in r.text
    assert "Total: $24.00 USD" in r.text
    assert "View invoice" not in r.html and "Paid with" not in r.text
    with_invoice = renderer.render("receipt", {**RECEIPT, "invoice_url": "https://i/1"})
    assert "View invoice" in with_invoice.html and "https://i/1" in with_invoice.text


def test_html_is_escaped_text_is_not(renderer):
    r = renderer.render("alert", {"title": "Hi", "message": "<script>x()</script> & co"})
    assert "<script>" not in r.html
    assert "&lt;script&gt;x()&lt;/script&gt; &amp; co" in r.html
    assert "<script>x()</script> & co" in r.text


def test_missing_variable_raises(renderer):
    with pytest.raises(TemplateError, match="login_url"):
        renderer.render("magic_link", {"expires_minutes": 15})


def test_unknown_template_raises(renderer):
    with pytest.raises(TemplateError, match="missing file"):
        renderer.render("no_such_template", {})


@pytest.mark.parametrize("bad", ["", "../etc", "_layout.html", ".hidden", "a/b"])
def test_bad_template_names_rejected(renderer, bad):
    with pytest.raises(TemplateError):
        renderer.render(bad, {})


def test_reserved_keys_rejected(renderer):
    with pytest.raises(TemplateError, match="reserved"):
        renderer.render("alert", {"title": "t", "message": "m", "brand": {}})


def test_subject_header_injection_rejected(renderer):
    with pytest.raises(TemplateError, match="one line"):
        renderer.render("alert", {"title": "Hi\r\nBcc: evil@example.com", "message": "m"})


def test_product_dir_overrides_and_adds_templates(tmp_path):
    (tmp_path / "magic_link").mkdir()
    (tmp_path / "magic_link" / "subject.txt").write_text("Log in to {{ brand.name }} now")
    welcome = tmp_path / "welcome"
    welcome.mkdir()
    (welcome / "subject.txt").write_text("Welcome, {{ first_name }}")
    (welcome / "body.html").write_text(
        '{% extends "_layout.html" %}{% block content %}<p>Hi {{ first_name }}</p>{% endblock %}')
    (welcome / "body.txt").write_text(
        '{% extends "_layout.txt" %}{% block content %}Hi {{ first_name }}{% endblock %}')

    r = Renderer(str(tmp_path), BRAND)
    assert r.render("magic_link", MAGIC).subject == "Log in to Acme now"
    w = r.render("welcome", {"first_name": "Ada"})
    assert w.subject == "Welcome, Ada" and "<p>Hi Ada</p>" in w.html and "Hi Ada" in w.text


def test_missing_text_body_is_an_error(tmp_path):
    t = tmp_path / "html_only"
    t.mkdir()
    (t / "subject.txt").write_text("s")
    (t / "body.html").write_text("<p>x</p>")
    with pytest.raises(TemplateError, match="body.txt"):
        Renderer(str(tmp_path), BRAND).render("html_only", {})


def test_common_data_keys_are_free_to_use(renderer):
    r = renderer.render("alert", {"title": "t", "message": "m", "email": "x@y.co", "to": "z"})
    assert r.subject == "t"

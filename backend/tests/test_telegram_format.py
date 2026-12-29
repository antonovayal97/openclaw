"""Markdown → Telegram HTML formatting for agent replies."""

from app.utils.telegram_format import (
    markdown_to_telegram_html,
    split_telegram_html,
)


def test_bold_is_rendered_without_asterisks():
    assert markdown_to_telegram_html("**Погода и город**") == "<b>Погода и город</b>"


def test_heading_becomes_bold():
    assert markdown_to_telegram_html("## Городские решения") == (
        "<b>Городские решения</b>"
    )
    assert markdown_to_telegram_html("## C#") == "<b>C#</b>"


def test_nested_bold_and_italic_stay_balanced():
    assert markdown_to_telegram_html("**bold *italic***") == (
        "<b>bold <i>italic</i></b>"
    )


def test_markdown_link_becomes_clickable_anchor():
    text = "([Reuters](https://www.reuters.com/news))"
    assert markdown_to_telegram_html(text) == (
        '(<a href="https://www.reuters.com/news">Reuters</a>)'
    )


def test_bare_url_becomes_clickable_anchor():
    text = "Подробнее: https://example.com/news."
    assert markdown_to_telegram_html(text) == (
        'Подробнее: <a href="https://example.com/news">'
        "https://example.com/news</a>."
    )


def test_unsafe_link_scheme_is_not_linked():
    text = "[клик](javascript:alert(1))"
    assert markdown_to_telegram_html(text) == "клик"


def test_html_special_characters_are_escaped():
    assert markdown_to_telegram_html("1 < 2 & 3 > 2") == (
        "1 &lt; 2 &amp; 3 &gt; 2"
    )


def test_inline_code_and_fenced_code_block():
    assert markdown_to_telegram_html("`a < b`") == "<code>a &lt; b</code>"
    assert markdown_to_telegram_html("```python\nprint(1 < 2)\n```") == (
        '<pre><code class="language-python">print(1 &lt; 2)</code></pre>'
    )


def test_bullet_list_uses_bullet_character():
    assert markdown_to_telegram_html("- пункт **один**") == (
        "• пункт <b>один</b>"
    )


def test_blockquote_is_rendered():
    assert markdown_to_telegram_html("> цитата") == (
        "<blockquote>цитата</blockquote>"
    )


def test_split_keeps_tags_balanced_across_chunks():
    text = "<b>" + ("слово " * 100) + "</b>"
    chunks = split_telegram_html(text, limit=120)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 120
        assert chunk.count("<b>") == chunk.count("</b>")
        assert chunk.startswith("<b>")
        assert chunk.endswith("</b>")


def test_split_short_text_is_unchanged():
    assert split_telegram_html("<b>привет</b>") == ["<b>привет</b>"]

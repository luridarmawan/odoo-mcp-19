# Markdown to HTML conversion

Text that Odoo renders as HTML is converted from Markdown before it is sent.
Code: `src/odoo_mcp/markdown_html.py`. Tests: `tests/test_markdown_html.py`.

## Why

Assistants write Markdown. Odoo stores `html` fields (`project.task.description`,
`sale.order.note`, …) and chatter bodies as HTML. Sent as-is, Markdown shows up as one run-on
line with literal `**` and `#`. `message_post` also escapes any `body` sent without
`body_is_html=True`, so even real HTML shows its tags.

## What is converted

| Call | Value converted | Notes |
|---|---|---|
| `create` | every string value of an `html` field in `vals_list` | field types come from the cached compact `fields_get` |
| `write` | every string value of an `html` field in `vals` | same |
| `message_post` | `body` | also sets `body_is_html=True` unless the caller passed `body_is_html` |
| `activity_schedule` | `note` | |

It applies to both `execute_method` and `batch_execute`. For `create` and `write` the vals may
be positional (`args_json`) or named (`kwargs_json`). For `message_post` and `activity_schedule`
only the named argument is converted.

## What is left alone

- **A value that already contains HTML.** If the string has any tag Odoo's editor produces
  (`<p>`, `<br>`, `<div>`, `<ul>`, `<table>`, `<a>`, …) it is sent unchanged.
- **Fields that are not `html`.** A `char` or `text` field keeps its Markdown.
- **Empty strings and non-string values.**
- **Vals nested in x2many commands.** Only the top-level vals of the called model are converted.
- **Everything, when the schema cannot be loaded.** A failing `fields_get` logs a warning and
  the write goes out unconverted; a formatting step never blocks a write.

For `create` and `write`, a payload with no Markdown-looking string (no newline and none of
`* _ # > [ ~ |`, backtick or a list marker) skips the `fields_get` lookup entirely.

## Rendering rules

- CommonMark, plus tables and `~~strikethrough~~`.
- A single newline becomes a line break (`<br>`), as in a comment box.
- Raw HTML inside Markdown is escaped, not passed through: a stray `<` cannot become markup.

Example:

```python
execute_method("project.task", "message_post",
    args_json='[[42]]',
    kwargs_json='{"body": "**Done**\\n- tests pass\\n- deployed"}')
```

Odoo receives `body_is_html=True` and:

```html
<p><strong>Done</strong></p>
<ul>
<li>tests pass</li>
<li>deployed</li>
</ul>
```

## Safety gate

The conversion runs after the confirmation gate, on a copy of the payload. The confirmation
token is bound to the payload the caller sent, so the confirming re-call sends the same
Markdown again and the digest matches. The conversion is deterministic, so both calls would
produce the same HTML.

## Settings

| Variable | Default | Effect |
|---|---|---|
| `MCP_MARKDOWN_TO_HTML` | `true` | `0`, `false`, `no` or `off` disables the conversion. Read at call time. |

## Dependency

`markdown-it-py>=3`, declared in `pyproject.toml`.

## Limits

- `message_post` honours `body_is_html` for an internal API user only; for other users Odoo
  still escapes the body.
- A plain one-line `body` is still wrapped in `<p>…</p>` and posted as HTML.
- A value mixing Markdown with one HTML tag counts as HTML and is not converted.

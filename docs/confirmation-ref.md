# `confirmation_ref`: the confirmation nonce under a second name

A gated call now returns its single-use nonce as `confirmation_ref`, in a structured field and
in the text. Code: `src/odoo_mcp/server.py` (`_confirmation_hint`), `src/odoo_mcp/models.py`.

## Why

A write that needs confirmation returns `pending_confirmation=true` and a nonce the caller
must send back. The text used to read `confirmation_token='<nonce>'`. Some MCP gateways
(TeamThumb / Paperclip, for one) treat any `*_token='...'` assignment in tool output as a
credential and redact it. The nonce was removed before the assistant saw it, so a gated call
could never be confirmed through such a gateway.

## What changed

- **New response field.** `ExecuteMethodResponse` and `BatchExecuteResponse` carry
  `confirmation_ref`, set only when `pending_confirmation` is true.
- **New wording.** The `hint` of `execute_method` and the `error` of `batch_execute` label
  the nonce `confirmation_ref='<nonce>'`.
- **Tool descriptions** tell the assistant to pass the `confirmation_ref` back as
  `confirmation_token`.

## What did not change

- **The input argument is still `confirmation_token`.** The tool input schema is the same, so
  existing callers keep working.
- **The gate itself.** The nonce is still single-use, valid 120 seconds and bound to the exact
  model, method and payload. `confirmed=true` alone is still refused.

## Flow

```python
# Step 1: the gate answers with the nonce
execute_method("sale.order", "action_confirm", args_json='[[15]]')
# {
#   "success": false,
#   "pending_confirmation": true,
#   "confirmation_ref": "ymzyOtsZTDTJpKKysu_xWQ",
#   "hint": "Re-call execute_method with confirmed=true, passing confirmation_ref as the
#            confirmation_token argument (confirmation_ref='ymzyOtsZTDTJpKKysu_xWQ').",
#   ...
# }

# Step 2: same arguments, plus confirmed and the nonce
execute_method("sale.order", "action_confirm", args_json='[[15]]',
    confirmed=True, confirmation_token='ymzyOtsZTDTJpKKysu_xWQ')
```

`batch_execute` works the same way: the nonce is in `confirmation_ref` and in the `error`
text, and it is bound to the whole operations list.

## Compatibility

A client that parsed the nonce out of the old `confirmation_token='…'` text must read the
`confirmation_ref` field instead (or the new `confirmation_ref='…'` text).

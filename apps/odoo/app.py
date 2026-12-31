"""What Take-back knows about Odoo: which rows are its own housekeeping, and how to say the rest in words.

Nothing here decides what is held or rewound. A row left out below is still in the captured machine, and a rewind
still takes it back; it is only not worth a pause, or not worth a line.
"""

from __future__ import annotations

import asyncio
import re

from takeback.cells import Cell
from takeback.changes import Change, net

NAME = "odoo"
START = "/odoo/sales"
WARM = ["/odoo/sales/5", "/odoo/customers", "/odoo/inventory", "/odoo/accounting", START]

# Sessions, presence, caches and counters: written by looking at a page, and by nobody's decision.
HOUSEKEEPING = re.compile(
    r"^(bus_|ir_logging|res_users_log|ir_cron|ir_sessions|ir_attachment$|mail_presence|res_device|web_tour|"
    r"base_registry|orm_signaling|ir_profile|digest)"
)
# Stored, but with no meaning of their own to whoever decides: links, followers, and the pop-ups Odoo keeps as rows.
QUIET = re.compile(
    r"^(mail_|.*_rel$|res_users$|res_users_settings|wizard|"
    r".*(wizard|_make_invoice|_register|_advance_|cancel$|confirmation))"
)
SYSTEM = re.compile(r"^(ir_|res_config|res_groups|base_module|theme_)")
DULL = re.compile(
    r"(^(write|create)_|_html$|_normalized$|failure_|reservation_date|date_deadline|_digest|warehouse_id$|"
    r"^display_name$|^complete_name$|^commercial_partner_id$|^access_token$|^sequence_number$)"
)
SHOWN_WHEN_NEW = (
    "street", "partner_id", "amount_total", "list_price", "price_extra", "fixed_price", "product_uom_qty",
    "state", "origin", "value",
)  # fmt: skip


def _name(change: Change) -> str:
    row = change.new or change.old
    name = row.get("complete_name") or row.get("name") or row.get("default_code") or ""
    return f"{change.table.replace('_', ' ')} #{change.id}" + (f' "{name[:60]}"' if name else "")


def describe(changes: list[Change]) -> list[str]:
    """A line for each stored record that is now different, from what it was to what it is."""
    lines, system = [], 0
    for change in net([c for c in changes if not HOUSEKEEPING.match(c.table)]):
        if SYSTEM.match(change.table):
            system += 1
            continue
        if QUIET.match(change.table):
            continue
        if change.op == "UPDATE":
            diff = [f"{k} {str(a)[:50]} -> {str(b)[:50]}" for k, (a, b) in change.diff.items() if not DULL.search(k)]
            if diff:
                lines.append(f"changes {_name(change)}: " + "; ".join(diff[:8]))
        elif change.op == "INSERT":
            shown = [f"{k}={str(change.new[k])[:40]}" for k in SHOWN_WHEN_NEW if change.new.get(k)]
            lines.append(f"creates {_name(change)}: " + "; ".join(shown))
        else:
            lines.append(f"deletes {_name(change)}")
    if system:
        lines.append(f"saves a system setting ({system} internal records, no business records)")
    return list(dict.fromkeys(lines))


async def mail_settled(cell: Cell, changes: list[Change], limit: float = 4) -> list[str]:
    """Waits until Odoo has handed over the mail that these changes made, and says which it has not.

    Odoo sends after its transaction has committed. The gateway sees only mail that reached it, so a mail still on its
    way would be missing from what the reviewer is shown. This asks the app itself.

    Some mail Odoo does not send but queues for a job that runs every hour; a delivery that was opened from the menu
    does that, and the same one opened by its address does not. Scheduled jobs are off in the machine, so this does
    what the job would: it has Odoo send them, now, while it can still be seen what caused them."""
    made = sorted({c.id for c in changes if c.table == "mail_mail" and c.op == "INSERT" and c.id})
    if not made:
        return []
    now = asyncio.get_running_loop().time
    began, pushed = now(), False
    while True:
        rows = await cell.ask(
            "sql",
            q="select mm.id||'|'||mm.state||'|'||(mm.scheduled_date > now() at time zone 'utc' is true)||'|'"
            "||coalesce(m.subject,'')||'|'||coalesce(mm.failure_reason,'') "
            "from mail_mail mm join mail_message m on m.id=mm.mail_message_id "
            f"where mm.id in ({','.join(made)}) and mm.state in ('outgoing','exception')",
        )
        left = [line.split("|", 4) for line in rows["out"].split("\n") if line]
        queued = [int(id) for id, state, later, *_ in left if state == "outgoing" and later == "false"]
        if queued and not pushed and now() - began > 0.5:
            pushed = True
            await cell.ask("call", model="mail.mail", method="send", args=[queued])
        elif not queued or now() - began > limit:
            return [
                f'Odoo has not sent "{subject[:80]}" yet and may still do so'
                if state == "outgoing"
                else f'Odoo could not hand over "{subject[:80]}": {why[:120]}'
                for _, state, _, subject, why in left
            ]
        await asyncio.sleep(0.1)


async def warm(cell: Cell) -> None:
    """Opens the pages an agent is likely to open, so that no run pays for the first look at them."""
    for url in WARM:
        await cell.ask("act", a={"action": "goto", "url": url})
    await cell.ask("act", a={"action": "wait"})

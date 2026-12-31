from takeback.changes import net, parse


def test_insert_with_quotes_and_nulls():
    c = parse(
        "table public.res_partner: INSERT: id[integer]:7 name[character varying]:'O''Brien, new-tuple: x' street[character varying]:null active[boolean]:true"
    )
    assert (c.table, c.op, c.id) == ("res_partner", "INSERT", "7")
    assert c.new == {"id": "7", "name": "O'Brien, new-tuple: x", "street": None, "active": "true"}


def test_update_keeps_what_was():
    c = parse(
        "table public.sale_order: UPDATE: old-key: id[integer]:5 state[character varying]:'draft' note[text]:'say new-tuple: twice' "
        "new-tuple: id[integer]:5 state[character varying]:'sale' note[text]:unchanged-toast-datum"
    )
    assert c.diff == {"state": ("draft", "sale")}
    assert c.new["note"] == "say new-tuple: twice"


def test_names_and_types_that_need_quoting():
    c = parse(
        "table public.\"user\": DELETE: \"order\"[integer]:1 tags[text[]]:'{a,b}' at[timestamp without time zone]:'2026-12-31 10:00:00' price[numeric]:-1.50"
    )
    assert c.table == "user"
    assert c.old == {"order": "1", "tags": "{a,b}", "at": "2026-12-31 10:00:00", "price": "-1.50"}


def test_lines_that_are_not_rows():
    assert parse("BEGIN 742") is None
    assert parse("COMMIT 742") is None


def row(op, old=None, new=None):
    def fields(d):
        return " ".join(f"{k}[text]:'{v}'" for k, v in d.items())

    body = f"old-key: {fields(old)} new-tuple: {fields(new)}" if op == "UPDATE" else fields(new or old)
    return parse(f"table public.t: {op}: {body}")


def test_net_folds_a_row():
    first, second = {"id": "1", "a": "x"}, {"id": "1", "a": "y"}
    assert net([row("UPDATE", first, second), row("UPDATE", second, first)]) == []
    assert net([row("INSERT", new=first), row("DELETE", old=first)]) == []
    [made] = net([row("INSERT", new=first), row("UPDATE", first, second)])
    assert (made.op, made.new["a"]) == ("INSERT", "y")
    [gone] = net([row("UPDATE", first, second), row("DELETE", old=second)])
    assert (gone.op, gone.old["a"]) == ("DELETE", "x")
    [back] = net([row("DELETE", old=first), row("INSERT", new=second)])
    assert back.diff == {"a": ("x", "y")}


def test_rows_without_an_id_are_not_folded():
    link = parse("table public.a_b_rel: INSERT: a_id[integer]:1 b_id[integer]:2")
    assert len(net([link, link])) == 2

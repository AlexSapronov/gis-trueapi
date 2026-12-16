"""Regression tests for safe accounting invoice ownership and historical reservations."""

from shipment_bulk import import_bulk
from shipment_report import latest_accounting_items
from test_shipment_bulk import excel, gtd_book, row
from test_warehouse import store


def accounting_line(number, good_id, quantity, declaration, sender, recipient):
    return [number, good_id, quantity, declaration, sender, recipient]


def test_changed_warehouse_number_does_not_reuse_or_release_historical_accounting_links(store):
    original = row(invoice=8414275, number="WH-OLD")
    accounting = gtd_book(accounting_line("ACC-OLD", 10, 100, "DT-OLD", original[-2], original[-1]))
    first = import_bulk(store, excel(original), accounting)
    document_id = first["results"][0]["document_id"]
    assert first["results"][0]["accounting_links"][0]["number"] == "ACC-OLD"

    changed = row(invoice=8414275, number="0F9M5")
    second = import_bulk(store, excel(changed), accounting)
    item = second["results"][0]
    assert item["document_id"] == document_id
    assert item["accounting_links"] == []
    assert item["gtd_state"] != "ready"

    with store.connection() as db:
        latest = latest_accounting_items(db)[document_id]
    assert latest["historical_accounting_bindings"]
    assert latest["historical_accounting_bindings"][0]["number"] == "WH-OLD"

    # A later task cannot consume the old Number after the identity-changing
    # import has replaced the latest report row.
    other = row(invoice=8414276, number="WH-OTHER")
    third = import_bulk(store, excel(other), accounting)
    assert third["results"][0]["accounting_links"] == []
    assert third["results"][0]["gtd_state"] != "ready"


def test_matching_marked_good_and_quantity_is_not_enough_when_full_composition_differs(store):
    marked = row(invoice=2, number="WH-2", good=10, quantity=100)
    unmarked = row(invoice=2, number="WH-2", good=11, pn="UNMARKED", quantity=5,
                   gtin="", flag="Нет")
    result = import_bulk(store, excel(marked, unmarked), gtd_book(gtd_row(marked)))

    item = result["results"][0]
    assert item["accounting_links"] == []
    assert item["gtd_state"] != "ready"


def test_two_accounting_numbers_are_never_combined_to_satisfy_one_task(store):
    task = row(invoice=3, number="WH-3", good=10, quantity=100)
    accounting = gtd_book(
        accounting_line("ACC-A", 10, 40, "DT-A", task[-2], task[-1]),
        accounting_line("ACC-B", 10, 60, "DT-B", task[-2], task[-1]),
    )

    item = import_bulk(store, excel(task), accounting)["results"][0]
    assert item["accounting_links"] == []
    assert item["gtd_state"] == "invalid"
    assert item["accounting_status"] == "ambiguous"


def test_one_accounting_number_can_contain_multiple_declaration_rows(store):
    task = row(invoice=4, number="WH-4", good=10, quantity=100)
    accounting = gtd_book(
        accounting_line("ACC-4", 10, 40, "DT-40", task[-2], task[-1]),
        accounting_line("ACC-4", 10, 60, "DT-60", task[-2], task[-1]),
    )

    item = import_bulk(store, excel(task), accounting)["results"][0]
    assert item["gtd_state"] == "ready"
    assert {(link["number"], link["declaration"], link["quantity"])
            for link in item["accounting_links"]} == {
                ("ACC-4", "DT-40", 40), ("ACC-4", "DT-60", 60)
            }


def test_unchanged_task_identity_preserves_exact_historical_binding(store):
    task = row(invoice=5, number="WH-5", good=10, quantity=100)
    accounting = gtd_book(
        accounting_line("ACC-5", 10, 40, "DT-40", task[-2], task[-1]),
        accounting_line("ACC-5", 10, 60, "DT-60", task[-2], task[-1]),
    )
    first = import_bulk(store, excel(task), accounting)["results"][0]
    second = import_bulk(store, excel(task), accounting)["results"][0]

    assert second["status"] == "unchanged"
    assert second["accounting_links"] == first["accounting_links"]
    assert second["gtd_state"] == "ready"


def test_linked_existing_uses_full_composition_when_task_is_absent_from_current_export(store):
    existing_marked = row(invoice=6, number="WH-6", good=10, quantity=100)
    existing_unmarked = row(invoice=6, number="WH-6", good=11, pn="UNMARKED",
                            quantity=5, gtin="", flag="Нет")
    created = import_bulk(store, excel(existing_marked, existing_unmarked))
    existing_id = created["results"][0]["document_id"]

    other = row(invoice=7, number="WH-7", good=99, quantity=1)
    accounting = gtd_book(
        accounting_line("ACC-6", 10, 100, "DT-10", existing_marked[-2], existing_marked[-1]),
        accounting_line("ACC-6", 11, 5, "DT-11", existing_marked[-2], existing_marked[-1]),
    )
    result = import_bulk(store, excel(other), accounting)

    linked = [item for item in result["results"] if item.get("document_id") == existing_id]
    assert len(linked) == 1
    assert linked[0]["accounting_status"] == "linked_existing"
    assert linked[0]["gtd_state"] == "ready"
    assert [(link["good_id"], link["quantity"]) for link in linked[0]["accounting_links"]] == [
        ("10", 100)
    ]

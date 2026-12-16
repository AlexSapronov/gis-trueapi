"""Regression coverage for strict accounting invoice identity and matching."""

from shipment_bulk import import_bulk
from shipment_report import latest_accounting_items
from test_shipment_bulk import excel, gtd_book, row
from test_warehouse import store


def accounting_line(number, good_id, quantity, declaration, sender, recipient):
    return [number, good_id, quantity, declaration, sender, recipient]


def history(store):
    with store.connection() as db:
        return latest_accounting_items(db)


def test_reimport_with_changed_warehouse_number_keeps_old_rows_reserved(store):
    original = row(invoice=8414275, number="WH-OLD")
    accounting = gtd_book(accounting_line("ACC-OLD", 10, 100, "DT-OLD",
                                          original[-2], original[-1]))
    first = import_bulk(store, excel(original), accounting)
    document_id = first["results"][0]["document_id"]
    assert first["results"][0]["accounting_links"][0]["number"] == "ACC-OLD"

    changed = row(invoice=8414275, number="0F9M5")
    second = import_bulk(store, excel(changed), accounting)
    item = second["results"][0]
    assert item["document_id"] == document_id
    assert item["accounting_links"] == []
    assert item["gtd_state"] != "ready"

    historical = history(store)[document_id]["historical_accounting_bindings"]
    assert any(binding["number"] == "WH-OLD" and
               binding["accounting_links"][0]["number"] == "ACC-OLD"
               for binding in historical)

    # The historical ACC-OLD row must not be offered to a different InvoiceId.
    other = row(invoice=8414276, number="WH-OTHER")
    third = import_bulk(store, excel(other), accounting)
    other_item = next(x for x in third["results"] if x["invoice_id"] == "8414276")
    assert other_item["accounting_links"] == []
    assert other_item["gtd_state"] != "ready"


def test_same_marked_good_and_quantity_with_different_full_composition_is_not_matched(store):
    marked = row(invoice=2, number="WH-2", good=10, quantity=100)
    unmarked = row(invoice=2, number="WH-2", good=11, pn="UNMARKED",
                   quantity=5, gtin="", flag="Нет")
    accounting = gtd_book(accounting_line("ACC-2", 10, 100, "DT-10",
                                          marked[-2], marked[-1]))

    item = import_bulk(store, excel(marked, unmarked), accounting)["results"][0]
    assert item["accounting_links"] == []
    assert item["gtd_state"] != "ready"


def test_two_accounting_numbers_cannot_be_combined_by_party_goodid_and_quantity(store):
    task = row(invoice=3, number="WH-3", good=10, quantity=100)
    accounting = gtd_book(
        accounting_line("ACC-A", 10, 40, "DT-A", task[-2], task[-1]),
        accounting_line("ACC-B", 10, 60, "DT-B", task[-2], task[-1]),
    )

    item = import_bulk(store, excel(task), accounting)["results"][0]
    assert item["accounting_links"] == []
    assert item["gtd_state"] == "invalid"
    assert item["accounting_status"] == "ambiguous"


def test_one_accounting_number_can_have_multiple_declaration_rows(store):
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


def test_unchanged_task_identity_preserves_historical_links(store):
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


def test_linked_existing_requires_exact_full_composition_including_unmarked_lines(store):
    existing_marked = row(invoice=6, number="WH-6", good=10, quantity=100)
    existing_unmarked = row(invoice=6, number="WH-6", good=11, pn="UNMARKED",
                            quantity=5, gtin="", flag="Нет")
    existing_id = import_bulk(store, excel(existing_marked, existing_unmarked))[
        "results"
    ][0]["document_id"]

    other = row(invoice=7, number="WH-7", good=99, quantity=1)
    accounting = gtd_book(
        accounting_line("ACC-6", 10, 100, "DT-10",
                        existing_marked[-2], existing_marked[-1]),
        accounting_line("ACC-6", 11, 5, "DT-11",
                        existing_marked[-2], existing_marked[-1]),
    )
    result = import_bulk(store, excel(other), accounting)

    linked = [item for item in result["results"] if item.get("document_id") == existing_id]
    assert len(linked) == 1
    assert linked[0]["accounting_status"] == "linked_existing"
    assert linked[0]["gtd_state"] == "ready"
    assert [(link["good_id"], link["quantity"])
            for link in linked[0]["accounting_links"]] == [("10", 100)]

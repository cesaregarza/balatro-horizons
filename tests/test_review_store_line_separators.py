"""Review stores must read back free text holding Unicode line separators.

Rows are written with ``ensure_ascii=False``, so U+2028, U+2029 and U+0085 land raw inside JSON
strings. Only "\\n" ends a row.
"""

from balatro_horizons.contracts import AnnotationInput
from balatro_horizons.review.service import ReviewService
from balatro_horizons.workbench.service import WorkbenchService

SEPARATORS = ("\u2028", "\u2029", "\u0085")
EPISODE = "0123456789abcdef0123456789abcdef"  # synthetic; identifiers are 32 hex digits


def test_exposure_store_reads_rows_with_unicode_line_separators(store):
    service = ReviewService(store)
    for separator in SEPARATORS:
        service.expose(EPISODE, "operator_status", note=f"before{separator}after")
    raw = (service.root / (EPISODE + "-exposure.jsonl")).read_text()
    assert all(separator in raw for separator in SEPARATORS)
    records = service.exposure(EPISODE)["records"]
    assert [row["note"] for row in records] == [f"before{s}after" for s in SEPARATORS]


def test_annotation_store_reads_rows_with_unicode_line_separators(store, episode):
    service = WorkbenchService(store)
    token = service.open(episode)["review_token"]
    written = [
        service.annotate(
            token,
            AnnotationInput(
                start_decision=0,
                end_decision=0,
                judgment="concern",
                mechanism_summary=f"pasted{separator}text",
                confidence="medium",
            ),
        )
        for separator in SEPARATORS
    ]
    assert service.annotations(episode) == written
    assert [row["mechanism_summary"] for row in written] == [f"pasted{s}text" for s in SEPARATORS]


def test_stores_written_without_separators_read_back_unchanged(store):
    service = ReviewService(store)
    rows = [{"kind": "plain", "index": index, "text": "ordinary text"} for index in range(3)]
    for name in (EPISODE + "-exposure.jsonl", EPISODE + "-annotations.jsonl"):
        for row in rows:
            service._append(service.root / name, row)
    assert service.exposure(EPISODE)["records"] == rows
    assert service.annotations(EPISODE) == rows

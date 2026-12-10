# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Measure the slop a document needs to match a proximity query, and compare it with the rule.

For each built-in case it indexes one throwaway document, finds the smallest N for
which "terms"~N matches it, and prints that next to the spread rule (largest minus
smallest of docPosition - queryPosition) and next to the "sum of moves" rule that
only agrees with it for two and three terms.

    uv run scripts/proximity_slop.py http://localhost:8983/solr/<core> [--field title]

The field must be analyzed text that keeps positions (a text_en or text_general
field, not a string field). The core needs only `id` as a required field. Documents
use the id prefix `proximity-slop.` and are deleted at the end; the script never
touches other ids.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

PREFIX = "proximity-slop."
MAX_SLOP = 12

# (query terms, document text); query terms are not stopwords, document text may hold "and"/"the".
CASES = [
    ("red green", "red green"),
    ("red green", "red tasty green"),
    ("red green", "red very tasty homemade green"),
    ("red green", "green red"),
    ("red green", "green tasty red"),
    ("red green", "red and the green"),
    ("red green blue", "blue red green"),
    ("red green blue", "blue green red"),
    ("red green blue gold", "red green tasty homemade blue gold"),
    ("red green blue gold", "red tasty green homemade blue gold"),
]


def request(
    core: str, path: str, params: dict | None = None, body: object = None
) -> dict:
    url = f"{core}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        sys.exit(f"{url}: HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as e:
        sys.exit(f"{url}: {e.reason}")


def offsets(query: str, doc: str) -> list[int]:
    """docPosition - queryPosition for each query term; stopwords keep their position number."""
    doc_words = doc.split()
    return [doc_words.index(term) - i for i, term in enumerate(query.split())]


def spread(xs: list[int]) -> int:
    return max(xs) - min(xs)


def sum_of_moves(xs: list[int]) -> int:
    best = min(range(min(xs), max(xs) + 1), key=lambda s: sum(abs(x - s) for x in xs))
    return sum(abs(x - best) for x in xs)


def measured_slop(core: str, field: str, doc_id: str, query: str) -> int | None:
    for n in range(MAX_SLOP + 1):
        found = request(
            core,
            "select",
            {
                "q": f'"{query}"~{n}',
                "df": field,
                "defType": "lucene",
                "fq": f'id:"{doc_id}"',
                "rows": 0,
                "wt": "json",
            },
        )["response"]["numFound"]
        if found:
            return n
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("core", help="core URL, e.g. http://localhost:8983/solr/<core>")
    parser.add_argument(
        "--field", default="title", help="analyzed text field (default: title)"
    )
    args = parser.parse_args()
    core = args.core.rstrip("/")

    docs = [{"id": f"{PREFIX}{i}", args.field: doc} for i, (_, doc) in enumerate(CASES)]
    request(core, "update", {"commit": "true"}, docs)
    try:
        print(f"{'query':<22} {'document':<38} {'spread':>6} {'sum':>4} {'solr':>5}")
        for i, (query, doc) in enumerate(CASES):
            xs = offsets(query, doc)
            solr = measured_slop(core, args.field, f"{PREFIX}{i}", query)
            flag = "" if solr == spread(xs) else "  <-- spread rule disagrees"
            print(
                f"{query:<22} {doc:<38} {spread(xs):>6} {sum_of_moves(xs):>4} {solr!s:>5}{flag}"
            )
    finally:
        request(
            core, "update", {"commit": "true"}, {"delete": {"query": f"id:{PREFIX}*"}}
        )


if __name__ == "__main__":
    main()

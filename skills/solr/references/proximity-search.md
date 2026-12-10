# Proximity search: `"term1 term2"~N`

Verified against Lucene [9.12.3](https://github.com/apache/lucene/tree/releases/lucene/9.12.3) source (`SloppyPhraseMatcher.java`, `PhrasePositions.java`, `PhraseQuery.java`, `PhraseScorer.java`). The table under "Measured results" was produced by `scripts/proximity_slop.py` on live Solr 9.10.1 (Lucene 9.12.3) and Solr 8.11.4 (Lucene 8.11.4) nodes, which gave identical results; the other tables are hand calculations from the rule.

## What the syntax means

A phrase in quotes followed by `~N` asks for all its terms in one field value with a spread (defined below: the largest minus the smallest of `docPosition - queryPosition`) of at most `N`. `N` is a maximum, so a document that needs less also matches, and raising `N` only ever adds matches. `"a b"~0` is the plain phrase `"a b"`.

Positions are fixed at index time: the index analyzer numbers every token in a field value, and a search only reads those numbers. Nothing in the index moves; the query's layout is what is compared against them.

## The rule: spread of `docPosition - queryPosition`

Number the query terms 0, 1, 2, ... (their offset in the phrase). For each term, take its position in the document and subtract its offset. The slop the document needs is the largest of those values minus the smallest.

Source: [`PhrasePositions.java#L47-L55`](https://github.com/apache/lucene/blob/f965e930673c1f5cb478dc6a8907f5fc4ef7b539/lucene/core/src/java/org/apache/lucene/search/PhrasePositions.java#L47-L55)

```java
  /**
   * Go to next location of this term current document, and set <code>position</code> as <code>
   * location - offset</code>, so that a matching exact phrase is easily identified when all
   * PhrasePositions have exactly the same <code>position</code>.
   */
  final boolean nextPosition() throws IOException {
    if (count-- > 0) { // read subsequent pos's
      position = postings.nextPosition() - offset;
      return true;
```

Source: [`SloppyPhraseMatcher.java#L175-L207`](https://github.com/apache/lucene/blob/f965e930673c1f5cb478dc6a8907f5fc4ef7b539/lucene/core/src/java/org/apache/lucene/search/SloppyPhraseMatcher.java#L175-L207)

```java
  public boolean nextMatch() throws IOException {
    if (!positioned) {
      return false;
    }
    PhrasePositions pp = pq.pop();
    assert pp != null; // if the pq is not full, then positioned == false
    captureLead(pp);
    matchLength = end - pp.position;
    int next = pq.top().position;
    while (advancePP(pp)) {
      if (hasRpts && !advanceRpts(pp)) {
        break; // pps exhausted
      }
      if (pp.position > next) { // done minimizing current match-length
        pq.add(pp);
        if (matchLength <= slop) {
          return true;
        }
        pp = pq.pop();
        next = pq.top().position;
        assert pp != null; // if the pq is not full, then positioned == false
        matchLength = end - pp.position;
      } else {
        int matchLength2 = end - pp.position;
        if (matchLength2 < matchLength) {
          matchLength = matchLength2;
        }
      }
      captureLead(pp);
    }
    positioned = false;
    return matchLength <= slop;
  }
```

`end` is the largest `position` among the terms and `pp.position` the smallest (the queue pops the least), so `matchLength = end - pp.position` is the spread. The matcher repeatedly advances the term with the smallest `position` to its next occurrence and keeps the smallest `end - position` seen, so a term that occurs several times is matched at its best occurrence. The document matches when that minimum is `<= slop`.

Source: [`PhraseQuery.java#L249-L257`](https://github.com/apache/lucene/blob/f965e930673c1f5cb478dc6a8907f5fc4ef7b539/lucene/core/src/java/org/apache/lucene/search/PhraseQuery.java#L249-L257)

```java
   * <p>The slop is an edit distance between respective positions of terms as defined in this {@link
   * PhraseQuery} and the positions of terms in a document.
   *
   * <p>For instance, when searching for {@code "quick fox"}, it is expected that the difference
   * between the positions of {@code fox} and {@code quick} is 1. So {@code "a quick brown fox"}
   * would be at an edit distance of 1 since the difference of the positions of {@code fox} and
   * {@code quick} is 2. Similarly, {@code "the fox is quick"} would be at an edit distance of 3
   * since the difference of the positions of {@code fox} and {@code quick} is -2. The slop defines
   * the maximum edit distance for a document to match.
```

## Worked example

Document `apple very tasty homemade pie` has `apple` at 0 and `pie` at 4. Query `"apple pie"` gives `apple` offset 0 and `pie` offset 1:

| Term  | docPosition | offset | docPosition - offset |
| ----- | ----------- | ------ | -------------------- |
| apple | 0           | 0      | 0                    |
| pie   | 4           | 1      | 3                    |

Spread = 3 - 0 = **3**, so `"apple pie"~3` matches and `~2` does not. The same arithmetic for the swapped document `pie tasty apple` (`pie` 0, `apple` 2):

| Term  | docPosition | offset | docPosition - offset |
| ----- | ----------- | ------ | -------------------- |
| apple | 2           | 0      | 2                    |
| pie   | 0           | 1      | -1                   |

Spread = 2 - (-1) = **3**. A negative value just means that term sits before where the layout expects it.

Only differences matter, so it makes no difference that the analysis API (`/analysis/field`) numbers positions from 1 and Lucene from 0.

## Measured results

`scripts/proximity_slop.py` indexes one throwaway document per row and finds the smallest `N` for which `"query"~N` matches it. Output on Solr 9.10.1 and on 8.11.4 (identical), field `title` of type `text_en`:

| Query                 | Document                             | Spread | Sum of moves | Solr |
| --------------------- | ------------------------------------ | ------ | ------------ | ---- |
| `red green`           | `red green`                          | 0      | 0            | 0    |
| `red green`           | `red tasty green`                    | 1      | 1            | 1    |
| `red green`           | `red very tasty homemade green`      | 3      | 3            | 3    |
| `red green`           | `green red`                          | 2      | 2            | 2    |
| `red green`           | `green tasty red`                    | 3      | 3            | 3    |
| `red green`           | `red and the green`                  | 2      | 2            | 2    |
| `red green blue`      | `blue red green`                     | 3      | 3            | 3    |
| `red green blue`      | `blue green red`                     | 4      | 4            | 4    |
| `red green blue gold` | `red green tasty homemade blue gold` | 2      | 4            | 2    |
| `red green blue gold` | `red tasty green homemade blue gold` | 2      | 3            | 2    |

"Sum of moves" is the tempting model: the minimum total distance the terms travel to line up, with the whole phrase free to slide. It equals the spread for two and three terms and is larger whenever the two middle offsets differ, which first happens at four terms. The last two rows show it: two inserted words need slop 2 however many terms sit on either side.

## What the spread means in practice

| Situation                            | Slop needed                                                                                    |
| ------------------------------------ | ---------------------------------------------------------------------------------------------- |
| Same order, words inserted           | The total number of inserted words (`red green tasty homemade blue gold` has 2 inserted, so 2) |
| Two terms swapped, adjacent          | 2                                                                                              |
| Two terms swapped, `k` words between | `k + 2`                                                                                        |
| Three terms fully reversed           | 4                                                                                              |

`"a b"~1` therefore never matches `b a`. To accept both orders with up to `k` words between two terms, use `~(k + 2)`.

## Repeated and missing terms

The rule assumes each query term is different and present. A term missing from the value never matches, at any `N`. When a term repeats in the query (`"red red"`, `"red green red"`), the matcher gives each slot its own occurrence (repeater groups in `SloppyPhraseMatcher`), so a value with a single `red` never matches however large `N` is.

## Things that change the positions

- **Stopwords keep their position.** The `text_en` stop filter removes `and` and `the` from the token stream but not their place in the numbering, so `red and the green` needs slop 2 for `"red green"`, not 0. Analysis output for `apple and the pie`: `appl` at 1, `pie` at 4.
- **The query phrase is analyzed the same way.** `"red the green"` is parsed as `"red ? green"`, with offsets 0 and 2. At `~0` it matches `red pie green` and `red tasty green` but not `red green`, which needs `~1`. Number the query terms by their analyzed positions, not by how many survive.
- **The index analyzer decides the numbers.** Changing a stop list, a synonym filter or a word-delimiter filter changes positions only for documents indexed afterwards. Reindex after any analysis change (SKILL.md rule 24).
- **Multi-valued fields are separated by `positionIncrementGap`.** In `text_en` it is 100. With `topics` holding `["red", "green"]`, `"red green"~99` does not match and `"red green"~100` does. A later value starts after the end of the previous one (its last position plus one, so a trailing stopword counts) plus the gap, and the analysis API restarts numbering at 1 for every value, so add that start and not the gap alone. Keep `N` under the gap to stay inside one value.
- **Quotes are required.** `red green` without them is two independent terms with no positional check, and matches any document that has either word.

## Scoring

The slop decides whether a document matches; the score then sums a weight over every matching window in it. Source: [`PhraseScorer.java#L75-L83`](https://github.com/apache/lucene/blob/f965e930673c1f5cb478dc6a8907f5fc4ef7b539/lucene/core/src/java/org/apache/lucene/search/PhraseScorer.java#L75-L83)

```java
  @Override
  public float score() throws IOException {
    if (freq == 0) {
      freq = matcher.sloppyWeight();
      while (matcher.nextMatch()) {
        freq += matcher.sloppyWeight();
      }
    }
    return simScorer.score(docID(), freq);
  }
```

Source: [`SloppyPhraseMatcher.java#L170-L172`](https://github.com/apache/lucene/blob/f965e930673c1f5cb478dc6a8907f5fc4ef7b539/lucene/core/src/java/org/apache/lucene/search/SloppyPhraseMatcher.java#L170-L172)

```java
  float sloppyWeight() {
    return 1f / (1f + matchLength);
  }
```

A window with spread 0 weighs 1, spread 1 weighs 0.5, spread 2 weighs 0.33. The weights add up to the phrase frequency `freq`, which then goes through the similarity (BM25: term-frequency saturation, field-length norm, idf). Two consequences, both measured on Solr 9.10.1 and 8.11.4 (the same scores on both for the same index):

- A closer match does not always rank first. For `"red green"~1`, `red tasty green` (3 tokens, spread 1) scored 0.096 and `red green` followed by 16 more words (18 tokens, spread 0) scored 0.069 (index holding only these four test documents).
- Raising `N` can reorder documents that already matched, because a document gains extra weaker windows. With 8-token titles, `red green` plus six filler words (one exact match) ranks above `red pie green red pie pie pie green` at `~1` and `~2`, and below it from `~3`.

## edismax: `pf` and `ps`

With `defType=edismax`, `pf` adds an optional phrase-boost clause and `ps` sets its slop (default 0). It boosts ranking and does not filter. On Solr 9.10.1 and 8.11.4, `q=red green&qf=title&pf=title&ps=3` parses to:

```text
+(DisjunctionMaxQuery((title:red)) DisjunctionMaxQuery((title:green))) DisjunctionMaxQuery((title:"red green"~3))
```

and without `ps` the last clause is `title:"red green"` with no slop. To require proximity, put the quoted phrase with `~N` in `q` itself.

## Reproduce

```bash
uv run scripts/proximity_slop.py http://localhost:8983/solr/<core> --field title
```

To run it on a throwaway node (use `solr:8.11.4` for the older release), wait until the core answers, then add the field:

```bash
docker run -d --name solr-proximity -p 8983:8983 solr:9.10.1 solr-precreate demo
curl -s -H 'Content-Type: application/json' http://localhost:8983/solr/demo/schema -d '{"add-field":{"name":"title","type":"text_en","stored":true}}'
uv run scripts/proximity_slop.py http://localhost:8983/solr/demo --field title
```

The script adds ten documents with ids starting `proximity-slop.`, prints the table above, and deletes them in a `finally` block. It leaves every other document alone. It runs only its built-in cases; to measure your own query, run `select` with `q=<field>:"t1 t2"~N` and `fq=id:<doc id>` for increasing `N` until `numFound` is 1.

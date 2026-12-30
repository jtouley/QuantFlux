# A change of covenant itself

Every repository gets it with the next release, so a small mistake is four wrong builds. `CLAUDE.md` there has the working
rules. What to look for beyond them:

## A check that passes because nothing was checked

This is the worst kind here, since covenant's whole claim is that what can't be checked is refused.

- **Falsy is not missing.** `if given := table.custom("x")` treats `0`, `[]`, `false` and `""` as if the word weren't there. `0`
  and an empty list are often the strictest thing a contract can say. Ask for `is not None`.
- **An empty side.** No rows, no table in the earlier build, no base commit, no file: does the check then fail, say that it
  judged nothing, or pass? In DuckDB `max` of nothing and a comparison with
  null give null, `where null` keeps no row, and a count of what is broken is then 0. `0 / 0` is NaN, which is greater than any
  number, so there the same check refuses a table that has no rows yet.
- **A new early `continue`, `return` or `except`** in what compares, judges or serves. Which real failure now takes that
  way out? A comment that says another check covers it needs that check named and read.
- **Rounded, cut or sampled before it is compared.** Round what is shown, never what is judged.
- **Order of steps:** saved before checked for raw bytes; checked, then logged, then the pointer moved for a build.

## A word that isn't wired through

A new or changed property has to reach every place that reads properties. Walk them:

1. `contracts.py`: listed, checked for type and sense, with a message that says what to write. Its header describes it.
2. The generator or the checks (`words.py`, `generate.py`, `quality.py`, …), for a plain table, a `grain`, a `history`, an
   `incremental` one and a `source` of several, or refused there.
3. `change_classes.yaml`: in the class of what it does. A word that changes what is computed or refused is `rules`;
   `metadata` tells repositories that nothing has to be built again.
4. What makes a build's id and what explains a changed table, if it can change rows.
5. `docs/contracts.md` or `docs/models.md`, and the changelog's part for the version, saying what a repository must do.

## Rows

- Names: DuckDB folds case, Python doesn't. Compare lower case, quote what is written. A name may hold a space or a quote.
- Empty values in a join, `<>`, `not in`, a window or a hash. `is not distinct from` where empty equals empty.
- Ties in anything that picks a row. `round` of a `DOUBLE`. A `try_cast` whose failures nobody counts.
- YAML turns `on`, `yes` and `2026-01-01` into other things than text, depending on the loader.
- Does generated SQL change for repositories that changed nothing? That is allowed only if the changelog says so.

## What only a library gets wrong

- **A word of one project** in `src/`: a vendor, a product, a place or a domain word, also in a message or an example. It
  must read as well for any other repository.
- **A message without the way out.** It names the file, what is wrong and what to write. If a build may be private, it
  shows no value of a row.
- **A looser gate, a longer baseline, a widened default** that existing repositories get without asking.

## Its tests

- For each refusal and each check, is there a test in which it *fires*? One where the rule holds shows only that the SQL
  parses. Try it: if the check always returned "pass", would a test fail?
- Rows, not text: a test that looks for a piece of the SQL passes when that SQL is wrong.
- Both edges: exactly at the limit and just over it, none and one, empty and absent.

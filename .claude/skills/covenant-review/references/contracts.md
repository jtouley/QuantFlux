# A change of contracts

What passes every gate and is still wrong. Go through the parts that the change touches.

## Rows that go missing

- **An empty value fails a condition.** `<>`, `not in`, `not (…)` and a comparison all drop a row whose value is missing. When a column stops being `required`, or a source may leave it out, reread each `filter`, `keep`, `matching`,
  `where` of a measure, and join key that reads it, in every contract. Nothing refuses this.
- **A rule that repeats the filter proves nothing.** If a quality rule compares a table with its source under the same
  condition, both sides drop the same rows and it passes.
- **`matching … rows: keep`, `latest`, `keep`, `asofJoin` and `grain` drop rows by design.** Is the row that goes the one
  the description says? `unmatched: drop` leaves the newest rows out until there is one to take.
- **`grain` gives a row only for a group that exists.** A group with nothing in it has no row.

## A number that is there and wrong

- **`default` turns "not known" into a value.** A `0` for a missing amount lowers every average, median and minimum below it,
  and a sum hides that something is missing. Is it a zero in the world, or in the file? The same holds for
  `mapped … otherwise`, and for `coalesce` in SQL.
- **`last` takes the last row's value, empty or not.** For the newest known value it needs `where: [has <column>]`.
- **A figure of the wrong rows.** Does `count: rows` count orders or lines? Does the `sum` cross units, currencies or
  overlapping periods? Can a column that came by `from` be summed after one row became many?
- **An order by a date alone** where two things happen on one day.

## A promise that isn't kept

- Set each `description`, `purpose` and `usage` beside `grain`, `filter` and `measure`. Readers and agents take them as true.
- `primaryKey` says what one row is. Is it the least that tells rows apart, or was a column added until the check passed?
- A bump can be large enough and still not say what a reader loses: the same column with another meaning breaks them too.

## Leave given to a check

Each of these switches one off. Ask whether the reason is a fact, how much it lets through, and whether it is narrower than
the need:

| Word | What it lets pass |
| --- | --- |
| `expectedToChange` | any change of that column between builds, at any size. On the main figure of a table the release gate no longer guards what people read. It is for a value that moves by its nature, as a count that grows each week |
| `promises … severity: warning`, a rule at `warning` | broken rows are served |
| `mayLose`, `mayChange`, `shrink_limit` | that share of the rows gone or changed |
| `takenOut` | every row of up to `names` names that its list holds. Ask where the list comes from: a fault that puts a name there takes its rows out unseen. It should be made from the record of requests alone, and `names` be near the most of one build |
| `reportOnly`, `servable_if` | the table's rules decide nothing |
| `tolerateUnreadable`, `mayBeAbsent`, `missingCodes` | a bad or absent value becomes an empty one. Codes that give a reason belong in a `reasonFor` column |
| a `reasonFor` column under `leavesOut`, `has <value>` in a `where`, `coalesce` of such a value | readers no longer see that a figure was withheld, or take a sum of the known ones for a total |
| `mayEmpty`, `fill_limit` | a column that loses its values, all of them or that share |
| `keyMayBeEmpty` | rows without that part are one row, or repeat |
| `layer_exceptions`, `workarounds`, `sql: exceptions` or `levels` | that rule, for that file |

The other way round, a limit can hold a good build. Work out how many rows an ordinary load changes: late refunds, a
correction to last month, a shop that closes. If that is near the limit, someone will raise it in a hurry.

"The data is like that" is no reason. "The station resends its last 48 hours" is, and it asks for a limit, not for silence.

## One rule, one place

- The same decision in other words: a comparison turned round or negated, a set of values that is one short, a number here and a setting there, or a condition in a dbt test or in Python. The gate compares meaning
  only as far as DuckDB normalises it. When one place changes, the others don't. A true or false column with a name is the
  usual home, or a `$setting` or a `rule` of `covenant.yaml`.
- What the business decides (what counts as active, late or in season) belongs in a mart or in one named column below it, not in
  several models of the middle layer.

## SQL by hand

- Could a word of the contract say it? If so, that is the finding. The kinds of algorithm that stay by hand are listed
  under Exceptions in covenant's `docs/sql.md`. Is the named one true, and is only that step by hand?
- Its contract is all that guards it. Does a rule compare it with its source, so that a lost or doubled row is seen?
- A `ref` the contract doesn't name, a clock, a random value, or an order that ties gives another table each time.

# What dbt, DuckDB and contract reviews look for, as it applies here

Taken from the review advice of others and put in covenant's terms: jtouley/odcs-skills, dbt-labs/dbt-agent-skills,
motherduckdb/agent-skills, duckdb/duckdb-skills. What isn't here was left out because a gate does it or because it is for
another kind of project. Read it for changed contracts, models by hand and catalog entries.

## The contract, read as someone who uses the table

- Can they tell what one row is, how fresh it is, whom to ask, and what the table must not be used for?
- **Facts, not filler.** An owner, a limit, a delay or an allowed value has to come from the source, a person or the data. An invented one
  validates just as well, and somebody plans by it.
- A description says what the name can't: the unit, the time zone, what an empty value means, which rows are left out. One that repeats the column's name says nothing, and a
  wrong one is worse than none.
- A closed set of values is an `enum`. Is it what the publisher says it can send, or only what the sample held?

## The model

- **Why a new model, and not a column of one that is there?** Another grain is a reason. The same rows with one more
  column are not.
- **Follow a changed column down to the end:** each model, product, export and app query that reads it. Another meaning
  under the same name breaks them as surely as a rename, and only a person can see it.
- **Look at the data.** Count the rows, the keys and the empty values on both sides of a join or a `grain`. A sum that is
  right on the sample may be right because no key repeats there.
- **Two lists of children on one parent:** bring each down to the parent's key before they meet, or every row of the one
  counts once for each of the other.
- **A lookup that finds nothing** has three causes that look alike: the key is empty, no row has it, or it is written
  another way. A rule on how many find nothing tells the reader which.

## Rules and tests

- A rule is worth having where something can go wrong: where the grain changes, two sources meet, or text becomes a
  number. On a column handed through unchanged it only repeats the one before.
- What will somebody do when it fires? If nobody would do anything, it is noise, and the next real one is read as noise.

## The files

- **Types guessed from a file** change with the file. The catalog entry or the first model names each one, and a value that
  doesn't fit is counted, not dropped.
- **Leading zeros, thousands marks, `NA`, day before month:** codes stay text, and the words for missing are listed.
- **Several files read as one** go by column name, not by place. Which file wins when two hold a key?
- **New rows by the day they were made** miss a row corrected later. Load by when it changed, with an overlap, and keep the
  latest of each key.
- **A window of time** has one end in and one end out, in a named time zone. DuckDB casts a `TIMESTAMPTZ` to a date in the zone of
  the session.

## DuckDB in SQL by hand

- `/` on whole numbers gives a `DOUBLE`; `//` cuts. `0 / 0` is NaN, which sorts above every number.
- A cast rounds a decimal, and an `avg` of decimals is a `DOUBLE`. A `median` or a quantile of decimals is cut off at their own last digit:
  that of 6.79 and 6.80 is 6.79. A `sum` of `DOUBLE`s depends on the order of the rows.
- `try_cast` and `try_strptime` turn what they can't read into nothing, without a word.
- `arg_max(x, t)` passes over rows whose `x` is empty, so it may not be the value of the last row.
- `list`, `string_agg` and `first` have no order unless you give one. `limit` without an order picks any rows.
- `union` drops equal rows, `union all` keeps them; both go by place unless `by name` is said.

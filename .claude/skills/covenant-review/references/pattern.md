# Keeping to the pattern

covenant exists because several repositories had each grown their own way of doing the same thing. A change that works and
does it its own way starts that again. No failing test shows it, so say it in the review.

## Where each thing lives

| What | Its one home |
| --- | --- |
| a column, its type, its key, its figure, its limits | the contract of its model |
| a promise about rows, also one that stands in a dbt test by hand | a quality rule in the contract, or a key, a limit or a relationship there |
| what each contract has to fill in, such as its usage | `required:` in `covenant.yaml` |
| a condition or number that two models need | a named column below both, or a `$setting` or `rule` in `covenant.yaml` |
| a file from outside, its terms and its format | a catalog entry |
| the order of layers, an exception and its reason | `covenant.yaml` |
| the SQL, tests and docs of a model | written by covenant, by nobody else |
| how one kind of query is written | the committed form in covenant's `docs/sql.md` |
| a gate, an engine or a tool and its version | covenant's `src/covenant/lint/` and `pyproject.toml` |
| how a change is reviewed | this skill |

A second home is the finding, also when both say the same today.

## In a repository that uses covenant

The `boundary` gate reads Python and SQL. It doesn't read a Makefile, a shell script or a workflow, and it doesn't run
anything. So look there yourself:

- dbt called without covenant, a pointer to a build moved by hand, or files taken from `target/` or `lake/builds/` past
  the checks;
- a copy of a gate, or a setting that turns one off: a `.sqlfluff`, a `noqa`, `continue-on-error`, `|| true`, a check left out
  of the job that must pass;
- an engine or tool version of its own, or covenant named by a branch or a commit instead of a release;
- a macro, a generic test or a helper that does what a word of the contract does, or that a second repository would want;
- a copy of covenant's code, or a patch of it while it runs;
- a hand-edited skill under `.claude/skills` that covenant put there, or its rules written out again in `CLAUDE.md`.

What to ask for, in this order:

1. The word that says it. Name it and write the lines.
2. If no word does: an [issue in covenant](https://github.com/jtouley/covenant/issues/new/choose) that states the need without
   this project's names, and until it is released an entry under `workarounds:` with that issue's number. The code stays where
   it is until then.

Never ask that repository, or anyone working in it, to send code to covenant. It files the issue, and covenant decides on the
general form and builds it once. You may write the issue's text in the review; file it only if you were asked to.

## In covenant

- **A new word** needs a need that the present words can't meet, even put together. Which models would use it, in which
  repositories? What does it replace? Look in `docs/decisions/` for whether the list of words is closed, and what opens it.
- **Two ways to say one thing** is the drift itself, inside the library. If the new way is better, the old one is refused
  in the same change, and the refusal says what to write.
- **Another form of SQL** for a pattern that has one needs a measurement in the pull request: which data, how much faster, or
  which rows were wrong.
- **A key for one repository's habit** makes the others carry it. Is it a setting that any of them could want?
- **A gate outside `covenant lint`** is one that the other repositories don't get.

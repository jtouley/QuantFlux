{#
  One quality check from a contract (quality.py); ported from
  health-data-registry's odcs_check.sql. `measure_sql` is one SELECT returning
  one number over {object}, and over {calendar} for the NYSE sessions;
  `condition` is true when that number, named `value`, meets the contract's
  bound. The test returns a row when it does not.

  A missing number (NULL) raises an error, so dbt records a check that could not
  run, never a pass and never bad data. With `nothing_to_judge` (a value rule,
  whose NULL means the column holds no value) the error starts "Not evaluated",
  which quality.read_run_results reports apart. Both hold the build, whatever
  the rule's severity.
#}
{% test odcs_check(model, measure_sql, condition, nothing_to_judge=false) %}
{%- set measured = measure_sql | replace('{object}', model | string) -%}
{%- if '{calendar}' in measured -%}
  {%- set measured = measured | replace('{calendar}', ref('nyse_sessions') | string) -%}
{%- endif -%}
select value
from ({{ measured }}) as measured(value)
where case
    when value is null then error(
        {%- if nothing_to_judge %}'Not evaluated: no row has a value in this column, so there was nothing to check.'
        {%- else %}'The check returned no number, so it could not be judged.'{% endif -%}
    )
    else not ({{ condition }})
end
{% endtest %}

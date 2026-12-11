{#
  Generic tests the generated schemas use (transform_gen.py). Each returns the
  rows that break it.

  unique_key: a contract's key holds once. A duplicate fails the build; staging
  never resolves one by dropping a row.
  value_between: a column's values sit inside the contract's bounds.
#}
{% test unique_key(model, columns) %}
select
  {% for c in columns %}{{ adapter.quote(c) }}, {% endfor %}
  count(*) as rows_with_this_key
from {{ model }}
group by all
having count(*) > 1
{% endtest %}

{% test value_between(model, column_name, minimum=none, maximum=none) %}
select {{ adapter.quote(column_name) }}
from {{ model }}
where false
  {% if minimum is not none %} or {{ adapter.quote(column_name) }} < {{ minimum }}{% endif %}
  {% if maximum is not none %} or {{ adapter.quote(column_name) }} > {{ maximum }}{% endif %}
{% endtest %}

{#
  odcs_quality: one ODCS quality rule from a contract (quality.py). The query
  returns one number from ${table}; the test fails when the condition on that
  number is false or cannot be decided (a NULL fails closed).
#}
{% test odcs_quality(model, query, condition) %}
select value
from ({{ query | replace('${table}', model | string) }}) as measured(value)
where not coalesce({{ condition }}, false)
{% endtest %}

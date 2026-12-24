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
  values_are_read: every value of a raw contract that staging could not read as
  its type (staging.problem_select, ported from health-data-registry), one row
  each with its column, the reason, the value as sent and its file.
#}
{% test values_are_read(model, listing) %}
-- depends_on: {{ model }}
{{ listing }}
{% endtest %}

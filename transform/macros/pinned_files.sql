{#
  raw.pinned_files: how many files the build's pin names for each source, so the
  has_rows check can tell a source with no files yet from one whose files gave
  no rows. Written before any model runs. A run without a pin (never published)
  lists none, and has_rows then cannot judge an empty table.
#}
{% macro record_pinned_files() %}
{%- set pin = env_var('QUANTFLUX_BUILD_PIN', '') -%}
create or replace table raw.pinned_files as
{% if pin -%}
select key as source, json_array_length(value) as files
from json_each((select content from read_text('{{ pin | replace("'", "''") }}')), '$.inputs')
{%- else -%}
select NULL::varchar as source, NULL::bigint as files where false
{%- endif %}
{% endmacro %}

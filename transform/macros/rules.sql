{#- What more than one table works out, once. covenant.yaml names each under `rules`, and a contract calls it like a function. -#}

{#- When what is dated by a day alone counts as known: from midnight in New York at the end of that day. -#}
{% macro known_after(day) -%}
    timezone('America/New_York', cast({{ day }} + interval 1 day as timestamp))
{%- endmacro %}

{#- Only a 13F filed within 47 days of the quarter's end counts towards a price, so that no price changes after the 48th. -#}
{% macro filed_in_time(filed, quarter_end) -%}
    {{ filed }} <= {{ quarter_end }} + 47
{%- endmacro %}

{#- The fewest managers, or lines of a filing, from which a middle or a share is believed. -#}
{% macro enough_to_compare(how_many) -%}
    {{ how_many }} >= 5
{%- endmacro %}

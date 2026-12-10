---
hide:
  - toc
---
{%
    include-markdown "./../../templates/defaults/base/overlays/header.md"
    replace='{
    "OVERLAY_NAME": "Audio/Subtitle Language Count",
    "CODE_NAME": "language_count",
    "OVERLAY_LEVEL": "Movie, Show, Season, Episode",
    "DESCRIPTION": "an overlay based on the number of audio/subtitle languages available on each item within your library",
    "OVERLAY_LABEL": "audio/subtitle language count"
}'
%}
| Dual  | `dual`  | `20` |
| Multi | `multi` | `10` |

{% 
    include-markdown "./../../templates/defaults/base/mid.md"
    replace='{"CODE_NAME": "language_count", "collection_files": "overlay_files", "collections:": "overlays:"}' 
    include-tags='all|movie|show|episode|season' 
%}
    ```yaml
    libraries:
      Movies:
        overlay_files:
          - default: language_count
            template_variables:
              use_subtitles: true #(1)!
    ```

    1.  Display dual/multi subtitle images rather than audio languages

{% 
    include-markdown "./../../templates/defaults/base/overlays/variables_header.md"
    include-tags='all|back'
    exclude-tags='text-vars'
    replace='{
        "HORIZONTAL_OFFSET": "`0`",
        "HORIZONTAL_ALIGN": "`center`",
        "VERTICAL_OFFSET": "`30`",
        "VERTICAL_ALIGN": "`bottom`",
        "BACK_COLOR": "`#00000099`",
        "BACK_RADIUS": "`30`",
        "BACK_WIDTH": "`188`",
        "BACK_HEIGHT": "`105`"
    }'
%}
    {%
        include-markdown "./../../templates/variable_list.md"
        include-tags="builder_level|language_count-overlay|weight"
        rewrite-relative-urls=false
    %}

    {% include-markdown "./../../templates/variable_list.md" include-tags="sup1" rewrite-relative-urls=false replace='{"[`key`](#collection_section)": "`key`"}' %}

{% include-markdown "./../../templates/defaults/base/overlays/shared.md" end="<!--text-variables-->" replace='{"CODE_NAME": "language_count"}' %}
{% include-markdown "./../../templates/defaults/base/values.md" rewrite-relative-urls=false %}


    The Audio/Subtitle Language Count overlays use the [`library_search` Builder](../../files/builders/plex/search.md) for items with any number or <3 audio tracks.

---
hide:
  - toc
---
{%
    include-markdown "./../../templates/defaults/base/overlays/header.md"
    replace='{
    "OVERLAY_NAME": "AU Content Rating",
    "CODE_NAME": "content_rating_au",
    "OVERLAY_LEVEL": "Movie, Show, Season, Episode",
    "DESCRIPTION": "an overlay based on the Australia Rating on each item within your library",
    "OVERLAY_LABEL": "AU content rating"
}'
    replace-tags='{"rec-sub": "Requirements: Use the [Mass Content Rating Update Library Operation](../../../../config/operations.md#mass-metadata-update) with `mdb`, `omdb` or `tmdb` (with the [TMDb `region`](../../../../config/tmdb.md) set to `AU`) to update Plex to the Australia Rating."}'
    end='<!--table-before-->'
%}

| Rating | Key  |
|:-------|:-----|
| G      | `g`  |
| PG     | `pg` |
| M      | `m`  |
| MA15+  | `ma` |
| R18+   | `r`  |
| X18+   | `x`  |
| NR     | `nr` |

{% 
    include-markdown "./../../templates/defaults/base/mid.md"
    replace='{"CODE_NAME": "content_rating_au", "collection_files": "overlay_files", "collections:": "overlays:"}' 
    include-tags='all|movie|show|episode|season' 
%}
    ```yaml
    libraries:
      Movies:
        overlay_files:
          - default: content_rating_au
            template_variables:
              color: false #(1)!
    ```

    1.  Will set a white variant of the overlay images

{% 
    include-markdown "./../../templates/defaults/base/overlays/variables_header.md"
    include-tags='all|back'
    exclude-tags='text-vars'
    replace='{
        "HORIZONTAL_OFFSET": "`15`",
        "HORIZONTAL_ALIGN": "`left`",
        "VERTICAL_OFFSET": "`270`",
        "VERTICAL_ALIGN": "`bottom`",
        "BACK_COLOR": "`#00000099`",
        "BACK_RADIUS": "`30`",
        "BACK_WIDTH": "`305`",
        "BACK_HEIGHT": "`105`"
    }'
%}
    {%
        include-markdown "./../../templates/variable_list.md"
        include-tags="addon_image|builder_level|color"
        rewrite-relative-urls=false
    %}

{% include-markdown "./../../templates/defaults/base/overlays/shared.md" end="<!--text-variables-->" replace='{"CODE_NAME": "content_rating_au"}' %}
{% include-markdown "./../../templates/defaults/base/values.md" rewrite-relative-urls=false %}


    The AU Content Rating overlays use the [`library_search` Builder](../../files/builders/plex/search.md) with [filters](../../../files/filters) on a set of content ratings and map them into a single content rating as requested.

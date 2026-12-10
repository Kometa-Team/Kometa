---
hide:
  - toc
---
{%
    include-markdown "./../../templates/defaults/base/overlays/header.md"
    replace='{
    "OVERLAY_NAME": "DE Content Rating",
    "CODE_NAME": "content_rating_de",
    "OVERLAY_LEVEL": "Movie, Show, Season, Episode",
    "DESCRIPTION": "an overlay based on the FSK Rating on each item within your library",
    "OVERLAY_LABEL": "DE content rating"
}'
    replace-tags='{"rec-sub": "Requirements: Use the [Mass Content Rating Update Library Operation](../../../../config/operations.md#mass-metadata-update) with `mdb`, `omdb` or `tmdb` (with the [TMDb `region`](../../../../config/tmdb.md) set to `DE`) to update Plex to the FSK Rating."}'
    end='<!--table-before-->'
%}

| Rating | Key    |
|:-------|:-------|
| 0      | `0`    |
| 6      | `6`    |
| 12     | `12`   |
| 16     | `16`   |
| 18     | `18`   |
| BPjM   | `bpjm` |
| NR     | `nr`   |

{% 
    include-markdown "./../../templates/defaults/base/mid.md"
    replace='{"CODE_NAME": "content_rating_de", "collection_files": "overlay_files", "collections:": "overlays:"}' 
    include-tags='all|movie|show|episode|season' 
%}
    ```yaml
    libraries:
      Movies:
        overlay_files:
          - default: content_rating_de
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

{% include-markdown "./../../templates/defaults/base/overlays/shared.md" end="<!--text-variables-->" replace='{"CODE_NAME": "content_rating_de"}' %}
{% include-markdown "./../../templates/defaults/base/values.md" rewrite-relative-urls=false %}


    The DE Content Rating overlays use the [`library_search` Builder](../../files/builders/plex/search.md) with [filters](../../../files/filters) on a set of content ratings and map them into a single content rating as requested.

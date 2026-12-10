---
hide:
  - toc
---
{%
    include-markdown "./../../templates/defaults/base/overlays/header.md"
    replace='{
    "OVERLAY_NAME": "Ratings",
    "CODE_NAME": "ratings",
    "OVERLAY_LEVEL": "Movie, Show, Episode",
    "DESCRIPTION": "an overlay based on ratings from various sources including IMDb, TMDb, Floppy, MDBList, OMDb, AniDB, MAL, Serializd, and Rotten Tomatoes on each item within your library",
    "OVERLAY_LABEL": "ratings"
}'
    replace-tags='{"title-sub": "**Please read [Kometa Ratings Explained](../../../../kometa/guides/ratings.md) for more understanding on how Kometa interacts with ratings.**"}'
    end='<!--rec-sub-->'
%}

Requirements: Template Variables must be configured, otherwise this file will not apply any overlays.

Top badges selected by chart or certification lists also require an available rating from the configured source. List membership alone does not supply the number printed on the badge; items missing that rating are skipped.

Recommendations: If you use `rating1: critic`, `rating2: audience`, or `rating3: user`, use the [Mass Metadata Update Library Operation](../../config/operations.md#mass-metadata-update) to populate Plex's rating slots from your preferred source. Fetched sources do not require this step.

Silo libraries can use native stored ratings without external provider lookups:

| Source option | Stored value |
|:--------------|:-------------|
| `silo_imdb` | IMDb |
| `silo_tmdb` | TMDb |
| `silo_tomatoes` | Rotten Tomatoes critics |
| `silo_tomatoesaudience` | Rotten Tomatoes audience |
| `silo_user` | Active Silo profile's personal rating |

For example, replace `rating3: plex_imdb` with `rating3: silo_imdb`. Provider icons and percentage formatting follow the corresponding `plex_` options. Text overlays and value filters use the full names, such as `silo_imdb_rating`. Values are normalized to 0–10: Rotten Tomatoes percentages are divided by 10, and Silo's 1–5 user stars are multiplied by 2. Native values are read once per item per run; missing, hidden, or invalid ratings are skipped rather than fetched from another service.

`serializd` fetches Serializd's community rating directly and is available only for show- and episode-level overlays. It requires [Serializd authentication](../../config/serializd.md).

{% 
    include-markdown "./../../templates/defaults/base/mid.md"
    replace='{"CODE_NAME": "ratings", "collection_files": "overlay_files", "collections:": "overlays:"}' 
    include-tags='all|ratings|movie|show|episode' 
%}
    ```yaml
      Movies:
        overlay_files:
          - default: ratings
            template_variables:
              rating1: critic #(1)!
              rating1_image: imdb #(2)!
              rating2: audience #(3)!
              rating2_image: rt_popcorn #(4)!
              rating3: user #(5)!
              rating3_image: tmdb #(6)!
              horizontal_position: right #(7)!
        operations: #(8)!
          mass_critic_rating_update: imdb
          mass_audience_rating_update: mdb_tomatoesaudience
          mass_user_rating_update: tmdb
      TV Shows:
        overlay_files:
          - default: ratings
            template_variables:
              rating1: critic #(1)!
              rating1_image: imdb #(2)!
              rating2: audience #(3)!
              rating2_image: rt_popcorn #(4)!
              rating3: user #(5)!
              rating3_image: tmdb #(6)!
              horizontal_position: right #(7)!
          - default: ratings
            template_variables:
              builder_level: episode
              rating1: critic #(1)!
              rating1_image: imdb #(2)!
              rating2: audience #(3)!
              rating2_image: tmdb #(9)!
              horizontal_position: right #(7)!
        operations: #(8)!
          mass_critic_rating_update: imdb
          mass_audience_rating_update: mdb_tomatoesaudience
          mass_user_rating_update: tmdb
          mass_episode_critic_rating_update: imdb
          mass_episode_audience_rating_update: tmdb
    ```

    1.  In the first slot on the overlay, insert the value of the `critic` rating
    2.  In the first slot on the overlay, use the `imdb` image
    3.  In the second slot on the overlay, insert the value of the `audience` rating
    4.  In the second slot on the overlay, use the `rt_popcorn` image
    5.  In the third slot on the overlay, insert the value of the `user` rating
    6.  In the third slot on the overlay, use the `tmdb` image
    7.  Place the rating value to the right of the image
    8.  Operations are used to force ratings from third-party services into the Plex ratings slots.
    9.  In the second slot on the overlay, use the `tmdb` image

{% 
    include-markdown "./../../templates/defaults/base/overlays/variables_header.md"
    include-tags='all|back|back_padding|back_radius'
    replace='{
        "HORIZONTAL_OFFSET": "`30`",
        "HORIZONTAL_ALIGN": "`left`",
        "VERTICAL_OFFSET": "`0`",
        "VERTICAL_ALIGN": "`center`",
        "BACK_COLOR": "`#00000099`",
        "BACK_RADIUS": "`30`",
        "BACK_WIDTH": "`160`",
        "BACK_HEIGHT": "`160`",
        "BACK_PADDING": "`15`",
        "BACK_RADIUS": "`30`"
    }'
%}
    {%
        include-markdown "./../../templates/variable_list.md"
        include-tags="ratings-overlay|addon_image|builder_level"
        rewrite-relative-urls=false
        replace='{
            "`left`<br>": "`top`<br>",
            "`season` or ": ""
        }'
    %}

    {% include-markdown "./../../templates/variable_list.md"
       include-tags="sup1"
       rewrite-relative-urls=false
    replace='{"[`key`](#collection_section)": "`key`"}' %}

{% include-markdown "./../../templates/defaults/base/overlays/shared.md" replace='{"CODE_NAME": "ratings"}'
    replace-tags='{
        "title-sub": "These variables can be prepended with `rating1_`, `rating2_`, or `rating3_` to change that attribute on each rating individually.",
        "notes-sub": "**IMPORTANT**: To amend `horizontal_offset` and `vertical_offset` you **must** prepend the variable with `rating1_`, `rating2_`, or `rating3_`."
    }'
%}

{% include-markdown "./../../templates/defaults/base/values.md" rewrite-relative-urls=false %}


    The Ratings overlays use the [`library_search` Builder](../../files/builders/plex/search.md) on ratings as set on items in Plex.

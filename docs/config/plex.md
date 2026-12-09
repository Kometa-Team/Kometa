---
search:
  boost: 3
hide:
  - toc
---
# Plex Attributes

A [Plex](https://www.plex.tv/) URL and token are required for every library that uses Plex. Put them in this global `plex` block, in that library's `plex` block, or on a [`media_servers`](media_servers.md) entry with `type: plex`. A config whose libraries all select another server, such as Silo, Jellyfin, or Emby, can omit `plex`. See [at least one media server](media_servers.md) for the required connection choices.

A `plex` mapping can be either in the root of the config file as global mapping for all libraries, or you can specify the `plex` mapping individually per library.

```yaml title="config.yml Plex sample"
plex:
  url: http://192.168.1.12:32400
  token: ####################
  timeout: 60
  db_cache: 1024
  clean_bundles: true
  empty_trash: true
  optimize: false
  verify_ssl:
```

<div class="annotate" markdown>

| Attribute       | Description                                                                                                                           | Allowed Values (default in **bold**)                                      |                  Required                  |
|:----------------|:--------------------------------------------------------------------------------------------------------------------------------------|:--------------------------------------------------------------------------|:------------------------------------------:|
| `url`           | Plex server URL.                                                                                                                      | Any valid URL(1)<br><strong>Example:</strong> `http://192.168.1.12:32400` | :fontawesome-solid-circle-check:{ .green } |
| `token`         | Plex server authentication token                                                                                                      | Any valid token(2)                                                        | :fontawesome-solid-circle-check:{ .green } |
| `timeout`       | Timeout value for Plex server communication (in seconds)                                                                              | Integer, e.g. **`60`**                                                    |  :fontawesome-solid-circle-xmark:{ .red }  |
| `db_cache`      | Plex database cache size (in MB). Plex defaults to 40 and accepts 8 to 1024. Kometa uses 1024 for a larger value and 8 for a value from 1 to 7, and logs a warning. A negative value is a config error. `0` leaves the server's setting alone. Plex must be restarted for a change to take effect. | Integer from `8` to `1024`, or `0`, e.g. **`40`**                         |  :fontawesome-solid-circle-xmark:{ .red }  |
| `clean_bundles` | Run [Clean Bundles](https://support.plex.tv/articles/226836308-help/) after all collection files have been processed.                 | `true`, **`false`**, or any [schedule option](schedule.md)                |  :fontawesome-solid-circle-xmark:{ .red }  |
| `empty_trash`   | Run [Empty Trash](https://support.plex.tv/articles/200289326-emptying-library-trash/) after all collection files have been processed. | `true`, **`false`**, or any [schedule option](schedule.md)                |  :fontawesome-solid-circle-xmark:{ .red }  |
| `optimize`      | Run [Optimize Database](https://support.plex.tv/articles/226836308-help/) after all collection files have been processed.             | `true`, **`false`**, or any [schedule option](schedule.md)                |  :fontawesome-solid-circle-xmark:{ .red }  | 
| `verify_ssl`    | Enable or disable SSL verification for Plex only                                                                                      | `true`, **`false`**, or leave **blank**                                   |  :fontawesome-solid-circle-xmark:{ .red }  |

</div>

1.  You cannot use `https://app.plex.tv` as your `url` as that is invalid, you **must** provide the direct address you use to access your server.  There have been instances of issues when Kometa tries to communicate with Plex via a Proxy, so we suggest that Kometa is given direct, unfettered access to Plex to avoid any middle-man issues.
2.  If you need help finding your Plex Authentication Token, please see Plex's [support article](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). **Do not** use the Plex Token found in Plex's Preferences.xml file and **do not** use the token that you get via https://app.plex.tv.

If you set `optimize: true`, you may find that Plex becomes temporarily unresponsive after Kometa has finished running,  this is normal and expected behaviour which is reproducible if you run Optimize Database within the Plex UI.

# Important Token Notes:

The token you use with Kometa should ideally be a token you have generated expressly for Kometa's use.

It can be a web client token as described in this [support article](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).

It absolutely **should not** be a server token like you will find in your Plex `Preferences.xml` file.  Using a server token can cause problems like all your remote users losing their shares until you restart the server.

If you need help generating such a token you can use [this webapp](https://utilities.kometa.wiki/plex-oauth).

No information is logged.  However, if you want to run it locally, all the source is available [here](https://github.com/Kometa-Team/Plex-OAuth).

Another tool [unrelated to Kometa] to do the same thing with a local executable is available [here](https://github.com/BrenekH/go-plexauth).

# Multi-Plex Instance Setup:

The below config.yml extract details how to set up multiple Plex servers within the one Kometa instance, in this example there are two plex servers which are receiving the same Collection File:

If you are using multiple PLex servers that are owned by the same Plex account, you can use the same token for all.

```yaml title="config.yml multi-Plex instances"
libraries:
  Movies:
    collection_files:
      - file: config/Movies.yml
  Movies_on_Second_Plex:
    library_name: Movies
    collection_files:
      - file: config/Movies.yml
    plex:
      url: http://plex.boing.bong
      token: SOME_TOKEN
      timeout: 360
      db_cache: 1024
...
plex:
  url: http://plex.bing.bang
  token: SOME_TOKEN
  timeout: 60
  db_cache: 1024
  clean_bundles: false
  empty_trash: false
  optimize: false
...
```

The `plex` instance at the bottom is the "global" plex server. Unless otherwise specified, any connection to plex is 
assumed to be using that plex server. The first "Movies" library entry is on the global `plex` server.

The "Movies_on_Second_Plex" library is found on the second plex server. Note that this library has its own plex section that lists the attributes that differ from the global plex instance,
namely the `URL`, `token` and `timeout`. The library on the second server is also called "Movies", but since you can't have two keys (in this scenario, libraries) with the same name,
it is named Movies_on_Second_Plex in the config.yml, and the `library_name:` attribute contains the name of the library on the actual plex server.

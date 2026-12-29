---
glightbox: false
hide:
  - toc
---

<style>
.md-content h1, .md-content__button { display: none; }
.kometa-home-brand { text-align: center; }
.kometa-home-brand img { max-width: min(100%, 32rem); margin-bottom: 1rem; }
.kometa-home-tagline { margin: 0 auto 1.5rem; font-size: 1rem; }
.kometa-server-support {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: .75rem 1.25rem;
    margin: 1.5rem 0 2rem;
    padding: .85rem 1rem;
    border: 1px solid var(--md-default-fg-color--lightest);
    border-radius: .4rem;
    background: var(--md-code-bg-color);
}
.kometa-server-support small { display: block; color: var(--md-default-fg-color--light); }
.kometa-server-logos {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: clamp(.5rem, 2cqi, 1.4rem);
    width: min(100%, 26rem);
    margin-inline-start: auto;
}
.kometa-server-logos a { display: grid; place-items: center; border-radius: .25rem; }
.kometa-server-logos a:hover { background: var(--md-accent-fg-color--transparent); }
.kometa-server-logos a:focus-visible { outline: 2px solid var(--md-accent-fg-color); outline-offset: .2rem; }
.md-typeset .kometa-server-logos img { width: 100%; height: 2.5rem; object-fit: contain; }
@container (max-width: 46rem) {
    .kometa-server-support { justify-content: center; text-align: center; }
    .kometa-server-logos { margin-inline: auto; }
}
</style>

# Kometa

<div class="kometa-home-brand">
  <img class="off-glb" src="assets/images/icons/logo-full.png" alt="Kometa">
  <p class="kometa-home-tagline"><strong>Build a library that feels curated, not merely collected.</strong></p>
</div>

Kometa automates collections, artwork, overlays, playlists, and metadata across your media servers. Start with community-built Defaults or shape every detail in YAML.

<div class="kometa-server-support">
  <div>
    <strong>One workflow, multiple media servers</strong>
    <small>Connect one or manage several. <a href="config/media_servers.md">Compare compatibility &rarr;</a></small>
  </div>
  <div class="kometa-server-logos">
    <a href="config/plex.md" aria-label="Plex setup"><img class="off-glb" src="assets/images/media-servers/plex.png" alt="Plex"></a>
    <a href="config/jellyfin.md" aria-label="Jellyfin setup"><img class="off-glb" src="assets/images/media-servers/jellyfin.png" alt="Jellyfin"></a>
    <a href="config/jellyfin.md" aria-label="Emby setup"><img class="off-glb" src="assets/images/media-servers/emby.png" alt="Emby"></a>
    <a href="config/silo.md" aria-label="Silo setup"><img class="off-glb" src="assets/images/media-servers/silo-wordmark.png" alt="Silo"></a>
  </div>
</div>

## Where to start

<div class="grid cards" markdown>

-   :lucide-download: **Install Kometa**

    Set up Kometa, connect a media server, and complete your first run.

    [Get started](kometa/install/index.md)

-   :lucide-sparkles: **Use ready-made Defaults**

    Browse collections, overlays, and playlists you can add to your configuration.

    [Browse Defaults](defaults/guide.md#list-of-defaults-files)

-   :lucide-settings: **Create your own**

    Choose builders, filter their results, and define collections for your libraries.

    [Write collection files](files/collections.md)

-   :lucide-scan-search: **Get recommendations from your logs**

    Scan a Kometa log for tailored explanations, warnings, and recommended next steps.

    [Open Logscan](https://logscan.kometa.team/)

</div>

## Your first setup

1. **[Install Kometa](kometa/install/index.md)** using the guide for your platform.
2. **[Connect a media server](config/media_servers.md)** and add your [TMDb API key](config/tmdb.md).
3. **[Add Defaults](defaults/guide.md)** or your own collection files, then **[run Kometa](kometa/environmental.md#run)** to apply them.

!!! tip "Using a NAS or Kubernetes?"

    The installation guide includes unRAID, Kubernetes, QNAP, and Synology paths. If you are new to Kometa, follow the [Docker walkthrough](kometa/install/index.md#path-docker) first to understand the configuration and collection files used by those setups.

## See what you can create

### Collections

Group movies and shows by streaming service, genre, actor, decade, awards, or popularity. For example, create an IMDb Top 250 collection or keep a recently released collection up to date.

<div class="randomized half-height very-slow padded rounded stylized scroller">
  <div class="scroller__inner">
    <figure>
      <img src="assets/images/scrollers/collections/Max.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Metacritic%20Must%20See.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Shrek.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Animation.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Common%20Sense%20Selection.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Newly%20Released%20Episodes.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/UK.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Oscar%20Best%20Picture%20Winners.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/2000.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Plex%20Popular.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/IMDb%20Top%20250.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Food%20Network.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/best_director_winner.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Netflix.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Book.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/mcu.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/PG.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Hallmark.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/bafta_best_picture_winner.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/IMDb%20Popular.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/best_picture_winner.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Hulu.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/dcu.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/Disney%2B_originals.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/marvel.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/collections/RT%20Certified%20Fresh.jpg" loading="lazy">
    </figure>
  </div>
</div>
<figcaption style="text-align: center; max-width: 100%; margin-top: 0.1rem;" >
  Collections created using the <a href="defaults/guide.md">Kometa Defaults</a>
</figcaption>

### Overlays

Add information such as ratings or resolution to your posters. Start with [Default overlays](defaults/overlays/usage.md) or use overlay files shared by the community.

<div class="reversed randomized half-height very-slow padded rounded stylized scroller">
  <div class="scroller__inner">
    <figure>
      <img src="assets/images/scrollers/overlays/1.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/2.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/3.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/4.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/5.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/6.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/7.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/8.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/9.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/10.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/11.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/12.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/13.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/14.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/15.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/16.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/17.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/18.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/19.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/20.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/21.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/22.jpg" loading="lazy">
    </figure>
    <figure>
      <img src="assets/images/scrollers/overlays/23.jpg" loading="lazy">
    </figure>
  </div>
</div>
<figcaption style="text-align: center; max-width: 100%; margin-top: 0.1rem;" >
  Overlays created using the <a href="defaults/guide.md">Kometa Defaults</a> or by community created Overlay Files
</figcaption>

### Metadata and automation

[Update titles, summaries, artwork, and more](files/updates.md) from files you can reapply or move between servers. Connect [Radarr](config/radarr.md) and [Sonarr](config/sonarr.md) to manage missing movies and shows, and explore [Community Configs](https://github.com/Kometa-Team/Community-Configs) for examples you can adapt.

## Built in the open

Kometa is open source and shaped by the people who use it.

<div class="grid cards" markdown>

-   :fontawesome-brands-github: **Contribute**

    Improve the code, [report documentation issues](https://github.com/Kometa-Team/Kometa-Wiki/issues), or [help with translations](https://translations.kometa.wiki/projects/kometa/#languages).

    [View Kometa on GitHub](https://github.com/Kometa-Team/Kometa)

-   :fontawesome-brands-discord: **Join the community**

    Get support, share ideas on [Reddit](https://www.reddit.com/r/kometa/), or [request a feature](https://features.kometa.wiki/).

    [Join Discord](https://kometa.wiki/en/latest/discord/)

-   :lucide-package-open: **Get Kometa**

    Download a release or pull the Docker image for your platform.

    [Releases](https://github.com/Kometa-Team/Kometa/releases) · [Docker Hub](https://hub.docker.com/r/kometateam/kometa)

</div>

{%
    include-markdown "templates/project.md"
    start="<!--sponsor-start-->"
    end="<!--sponsor-end-->"
%}

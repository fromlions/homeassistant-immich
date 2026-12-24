> **Fork of [outadoc/immich-home-assistant](https://github.com/outadoc/immich-home-assistant)**, the original
> integration by [@outadoc](https://github.com/outadoc). Upstream has not been updated since June 2024; this fork keeps
> it working with current Home Assistant and Immich v3 (the options flow fix, album and favorites listing through
> Immich's search endpoint, retries and timeouts). All credit for the integration goes to its author; upstream
> publishes no licence, and this fork exists as a GitHub fork of that public repository.
>
> **Install:** HACS → ⋮ → Custom repositories → `https://github.com/fromlions/homeassistant-immich`, category
> Integration. Remove the original Immich entry from HACS first if it is installed.

# Immich × Home Assistant ![GitHub Release](https://img.shields.io/github/v/release/outadoc/immich-home-assistant) ![GitHub Actions Workflow Status](https://img.shields.io/github/actions/workflow/status/outadoc/immich-home-assistant/validate.yml)

This custom integration for Home Assistant allows you to display random pictures from your Immich instance right inside your dashboards.

### What is Immich?

Immich is a "high performance self-hosted photo and video backup solution".  
[Find more on their website](https://immich.app).

### What is Home Assistant?

Home Assistant provides "open source home automation that puts local control and privacy first".  
[Find more on their website](https://www.home-assistant.io).

## Installation

Install this component _via_ [HACS](https://hacs.xyz).

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=immich-home-assistant&category=Integration&owner=outadoc)

Restart Home Assistant once the integration has been installed.

## What can I do with this project?

As a suggestion, you could use this integration to create a picture frame. You can create a "pane" dashboard, and display your picture entity inside of it:

```yaml
type: panel
title: Photo frame
path: photo-frame
icon: mdi:image-frame
subview: true
cards:
  - type: picture-entity
    entity: image.immich_favorite_image
    show_state: false
    show_name: false
    aspect_ratio: "16:9"
    fit_mode: contain
```

You can then use this dashboard on a dedicated device in kiosk mode.

You could even display in onto a Nest Hub device with the [Home Assistant Cast](https://www.home-assistant.io/integrations/cast/#home-assistant-cast) feature − you can finally say goodbye to Google Photos! 🎉

```yaml
- service: cast.show_lovelace_view
  data:
    entity_id: media_player.<your-chromecast-device>
    dashboard_path: lovelace
    view_path: photo-frame
```

![A Nest Hub 2 showing a cat picture, straight from Home Assistant](assets/demo.jpg)

## How does it work?

The integration can provide multiple `image` entities, which each correspond to an album. Each entity will switch to a new random image every 5 minutes.

These entities can be displayed using standard lovelace cards − for example, the `picture`, or `picture-entity` cards.

<img src="assets/entity-card.png" width="600" alt="Example usage: a picture card showing a picture from Immich">

### Pictures every screen can show

Each picture is served as a plain JPEG of at most 1920 pixels on its longest side. Some smart displays show nothing for
a larger one, such as a tall phone photo on a Nest Hub. The pictures in Immich are not changed.

### Going to the next or previous picture

The actions `immich.next_image` and `immich.previous_image` change the picture of an entity right away, for example from
a tap on a dashboard. An entity remembers its last 20 pictures until Home Assistant restarts. After going back, the
next picture is the one that followed; past the newest one it is a new random picture.

### What each picture tells

Next to the picture, every entity carries what Immich knows about it, as attributes:

| Attribute | What it holds |
|---|---|
| `media_filename`, `media_localdatetime`, `media_exif` | File name, the local time it was taken, and Immich's EXIF data (camera, place names) |
| `media_people` | The named people in it, in Immich's order: `name`, `age` on that day (when Immich has a birth date) and `picture`, a signed link to their face that works for 7 days. People hidden in Immich are left out |
| `media_albums` | The names of the albums it is in |
| `media_favorite`, `media_description` | Whether it is a favorite, and its description |
| `latitude`, `longitude` | Where it was taken, when known: a map card can show the entity on that spot |

Faces come from Home Assistant, not from Immich directly, so a dashboard never needs the API key.

## Configuration

You can set up the Immich integration right from the web UI.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=immich)

You will need to enter your instance's URL and an API key. You can generate it from your Account Settings, on your Immich instance.

<img src="assets/immich-api-key.png" width="600" alt="'API Keys' section on the Immich account settings page">

### Exposing other albums

By default, only the "Favorites" album is exposed as an entity.

You can expose more albums on the integration's options page.

> [!WARNING]  
> Exposing many albums might consume a lot of resources on your Home Assistant machine, and will also increase the number of calls to your Immich instance.

<img src="assets/entity-list.png" width="600" alt="A list of four image entities provided by the Immich integration">

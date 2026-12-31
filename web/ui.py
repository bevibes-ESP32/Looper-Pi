from __future__ import annotations

from html import escape
from pathlib import Path
from random import sample


PAGES = ("looper", "drummer", "setup")
TRACK_COLOR_CLASSES = (
    "track-tone--petrol",
    "track-tone--sage",
    "track-tone--ochre",
    "track-tone--coral",
    "track-tone--violet",
    "track-tone--turquoise",
)
PAGE_LABELS = {
    "looper": "LOOPER",
    "drummer": "DRUMMER",
    "setup": "SETUP",
}
TABLER_ICON_FILES = {
    "play": "player-play.svg",
    "stop": "player-stop.svg",
    "tap": "hand-click.svg",
    "metronome": "metronome.svg",
    "muted": "volume-off.svg",
    "volume": "volume-2.svg",
    "record": "player-record.svg",
    "overdub": "stack-plus.svg",
    "undo": "arrow-back-up.svg",
    "redo": "arrow-forward-up.svg",
    "clear": "eraser.svg",
    "sync": "arrows-left-right-bars.svg",
    "refresh": "refresh.svg",
}


def tabler_icon(name: str) -> str:
    filename = TABLER_ICON_FILES.get(name)
    if filename is None:
        raise ValueError(f"Unknown Tabler icon: {name}")
    icon_path = (
        Path(__file__).resolve().parent
        / "static"
        / "icons"
        / "tabler"
        / filename
    )
    try:
        svg = icon_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Unable to load Tabler icon {filename}: {exc}") from exc
    if not svg.startswith("<svg") or "</svg>" not in svg:
        raise RuntimeError(f"Tabler icon {filename} is not a valid SVG document.")
    return f'<span class="transport-icon" aria-hidden="true">{svg}</span>'


def logo_waveform() -> str:
    logo_path = Path(__file__).resolve().parent / "static" / "logo-waveform.svg"
    try:
        svg = logo_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError("Unable to load logo-waveform.svg") from exc
    if not svg.startswith("<svg") or "</svg>" not in svg:
        raise RuntimeError("logo-waveform.svg is not a valid SVG document.")
    return svg


def _page_navigation(initial_page: str) -> str:
    rendered_links = []
    for page, label in PAGE_LABELS.items():
        current_attribute = ' aria-current="page"' if page == initial_page else ""
        rendered_links.append(
            f'<a class="nav-link nav-link--{page}" href="#{page}" '
            f'data-page-link="{page}"{current_attribute}>{label}</a>'
        )
    links = "".join(rendered_links)
    return f'<nav class="page-navigation" aria-label="Navigation principale">{links}</nav>'


def _page_placeholders() -> str:
    content = {
        "drummer": (
            "Batterie par sections",
            "Le module Drummer sera ajouté après validation de l’interface MIDI d’Hydrogen.",
        ),
    }
    sections = []
    for page in PAGES[:-1]:
        if page == "looper":
            track_rows = []
            for number, color_class in enumerate(sample(TRACK_COLOR_CLASSES, 4), 1):
                track_rows.append(
                    f"""<article class="track-row {color_class}" data-loop-index="{number - 1}" data-loop-state="unavailable" aria-label="Piste {number}">
<div class="track-identity">
<span class="track-number" aria-hidden="true">{number}</span>
</div>
<div class="track-controls" role="group" aria-label="Commandes">
<div class="track-primary-actions">
<button class="track-command track-command--primary" data-track-button="primary" type="button" disabled aria-label="REC / PLAY / OVERDUB indisponibles">
<span class="track-command-icons" aria-hidden="true">
<span class="track-command-icon" data-primary-icon="record">{tabler_icon("record")}</span>
<span class="track-command-icon" data-primary-icon="play" hidden>{tabler_icon("play")}</span>
<span class="track-command-icon" data-primary-icon="overdub" hidden>{tabler_icon("overdub")}</span>
<span class="track-command-icon" data-primary-icon="unmute" hidden>{tabler_icon("volume")}</span>
<span class="track-command-badge">
<span data-history-icon="undo">{tabler_icon("undo")}</span>
<span data-history-icon="redo" hidden>{tabler_icon("redo")}</span>
</span>
</span>
</button>
<button class="track-command" data-track-button="secondary" type="button" disabled aria-label="STOP / MUTE indisponibles">
<span class="track-command-icons" aria-hidden="true">
<span class="track-command-icon">{tabler_icon("muted")}</span>
<span class="track-command-badge">{tabler_icon("clear")}</span>
</span>
</button>
</div>
<div class="track-secondary-actions">
<span class="track-led" role="img" aria-label="État de piste indisponible"></span>
<button class="track-sync" type="button" disabled aria-label="SYNC indisponible">{tabler_icon("sync")}</button>
</div>
</div>
<div class="track-timeline-block" aria-label="Progression et longueur indisponibles">
<div class="track-timeline" role="img" aria-label="Progression de lecture indisponible">
<span class="track-timeline-fill" aria-hidden="true"></span>
</div>
<output class="track-length" aria-label="Longueur de boucle indisponible">—</output>
</div>
<div class="track-volume">
<span class="track-control-label" aria-hidden="true">VOL</span>
<div class="track-volume-slider" data-track-volume role="slider" tabindex="-1" aria-orientation="vertical" aria-label="Volume de piste indisponible" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-disabled="true"></div>
<span class="track-volume-value" data-volume-value aria-hidden="true">N/D</span>
</div>
<div class="track-pan">
<span class="track-control-label" aria-hidden="true">PAN</span>
<button class="track-pan-knob" data-track-pan type="button" role="slider" disabled aria-orientation="horizontal" aria-label="Panoramique de piste indisponible" aria-valuemin="0" aria-valuemax="100" aria-valuenow="50" aria-valuetext="centre" aria-disabled="true">
<span class="track-pan-marker" aria-hidden="true"></span>
</button>
<span class="track-pan-scale" aria-hidden="true"><span>L</span><span>C</span><span>R</span></span>
</div>
<div class="track-vu" data-vu-meter data-target-level="0" data-current-level="0" role="img" aria-label="Niveau audio indisponible">
<div class="track-vu-heading" aria-hidden="true">
<span class="track-vu-label">VU</span>
<span class="track-vu-value" data-vu-value>N/D</span>
</div>
<div class="track-vu-meterline">
<span class="track-vu-ticks" aria-hidden="true"><span>0</span><span>-15</span><span>-30</span><span>-45</span><span>-60</span></span>
<span class="track-vu-scale" aria-hidden="true"><span class="track-vu-fill" data-vu-fill></span><span class="track-vu-clip-zone">CLIP</span></span>
</div>
</div>
</article>"""
                )
            sections.append(
                f'<section class="page-view page-view--looper" data-page-view="looper">'
                '<article class="module-card module-card--looper">'
                '<div class="looper-board" aria-label="Présentation de quatre pistes">'
                '<button class="single-multi" id="single-multi" type="button" disabled '
                'aria-label="Mode SINGLE / MULTI indisponible">'
                '<span class="single-multi-label"><span>SINGLE</span>'
                '<span class="single-multi-divider" aria-hidden="true"></span>'
                '<span>MULTI</span></span></button>'
                f'{"".join(track_rows)}'
                "</div></article></section>"
            )
            continue

        heading, description = content[page]
        sections.append(
            f'<section class="page-view page-view--{page}" '
            f'data-page-view="{page}"'
            f'{" hidden" if page != "looper" else ""}>'
            f'<article class="module-card module-card--{page}">'
            f'<p class="module-eyebrow">{PAGE_LABELS[page]}</p>'
            f"<h1>{heading}</h1><p>{description}</p>"
            "</article></section>"
        )
    return "".join(sections)


def render_app_shell(
    *,
    csrf_token: str,
    initial_page: str,
    shared_markup: str,
    xrun_markup: str,
    status_markup: str,
    setup_markup: str,
    scripts: str,
) -> str:
    if initial_page not in PAGES:
        initial_page = "looper"
    stylesheet_path = Path(__file__).resolve().parent / "static" / "app.css"
    try:
        stylesheet = stylesheet_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Unable to load Looper Pi stylesheet: {exc}") from exc

    navigation = _page_navigation(initial_page)
    placeholders = _page_placeholders()
    setup_page = (
        f'<section class="page-view page-view--setup" data-page-view="setup"'
        f'{" hidden" if initial_page != "setup" else ""}>'
        f'<article class="module-card module-card--setup">'
        f'<p class="module-eyebrow">{PAGE_LABELS["setup"]}</p>'
        f'<h1>R\u00e9glages audio</h1>'
        f'<p id="audio-settings-status" class="warning" aria-live="polite">'
        f"Lecture de l\u2019\u00e9tat des param\u00e8tres\u2026</p>{setup_markup}</article></section>"
    )
    page_script = f"""<script nonce="{escape(csrf_token, quote=True)}">
(() => {{
    const pageNames = new Set({list(PAGES)!r});
    const links = Array.from(document.querySelectorAll("[data-page-link]"));
    const pages = Array.from(document.querySelectorAll("[data-page-view]"));

    function showPage() {{
        const requested = window.location.hash.slice(1);
        const fallback = document.body.dataset.initialPage;
        const activePage = pageNames.has(requested)
            ? requested
            : (pageNames.has(fallback) ? fallback : "looper");
        for (const page of pages) {{
            const active = page.dataset.pageView === activePage;
            page.hidden = !active;
            page.classList.toggle("is-active", active);
        }}
        for (const link of links) {{
            if (link.dataset.pageLink === activePage) {{
                link.setAttribute("aria-current", "page");
            }} else {{
                link.removeAttribute("aria-current");
            }}
        }}
    }}

    window.addEventListener("hashchange", showPage);
    showPage();
}})();
</script>"""
    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#11131d">
<title>Looper Pi</title>
<style>{stylesheet}</style>
</head>
<body data-initial-page="{initial_page}">
<div class="app-shell">
<header class="app-header">
<div class="app-topbar">
<div class="brand-cluster">
<a class="brand" href="#looper" aria-label="Looper Pi — accueil">
<span class="brand-mark" aria-hidden="true">{logo_waveform()}</span>
<span><strong>Looper-Pi</strong><small>Loop. Create. Perform.</small></span>
</a>
</div>
{xrun_markup}
{navigation}
</div>
{shared_markup}
<section class="notification-zone" aria-label="Notifications">
<p id="transport-message" aria-live="polite"></p>
</section>
</header>
<main class="page-content" aria-label="Contenu de la page">
{placeholders}
{setup_page}
</main>
<footer class="app-footer">
{status_markup}
</footer>
</div>
{page_script}
{scripts}
</body>
</html>"""

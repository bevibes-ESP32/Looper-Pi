from __future__ import annotations

from html import escape
from pathlib import Path


PAGES = ("looper", "drummer", "songs", "setup")
PAGE_LABELS = {
    "looper": "LOOPER",
    "drummer": "DRUMMER",
    "songs": "SONGS",
    "setup": "SETUP",
}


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
        "looper": (
            "Pistes de boucle",
            "L’interface de contrôle SooperLooper n’est pas encore disponible.",
        ),
        "drummer": (
            "Batterie par sections",
            "Le module Drummer sera ajouté après validation de l’interface MIDI d’Hydrogen.",
        ),
        "songs": (
            "Morceaux et structures",
            "L’éditeur de morceaux et de structures n’est pas encore disponible.",
        ),
    }
    sections = []
    for page in PAGES[:-1]:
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
        f"<h1>Réglages audio</h1>{setup_markup}</article></section>"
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
<a class="brand" href="#looper" aria-label="Looper Pi — accueil">
<span class="brand-mark" aria-hidden="true">LP</span>
<span><strong>Looper Pi</strong><small>Performance workstation</small></span>
</a>
{navigation}
</div>
{shared_markup}
<section class="notification-zone" aria-label="Notifications">
<p id="transport-message" aria-live="polite"></p>
<p id="jack-action-status" aria-live="polite"></p>
<p id="audio-settings-status" class="warning" aria-live="polite">Lecture de l’état des paramètres…</p>
</section>
</header>
<main class="page-content" aria-label="Contenu de la page">
{placeholders}
{setup_page}
</main>
<footer class="app-footer">Looper Pi · Accès prévu au réseau local uniquement.</footer>
</div>
{page_script}
{scripts}
</body>
</html>"""

"""Sources connues : nom en base (table `sources`) -> classe. Ajouter une source = une ligne ici."""
from apps.server.scrapers.anime_sama import AnimeSamaSource

SOURCES = {
    AnimeSamaSource.name: AnimeSamaSource,
    # "franime": FranimeSource,  (phase 11)
}

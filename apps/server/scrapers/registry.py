"""Sources connues : nom en base (table `sources`) -> classe. Ajouter une source = une ligne ici."""
from apps.server.scrapers.anime_sama import AnimeSamaSource
from apps.server.scrapers.franime import FranimeSource

SOURCES = {
    AnimeSamaSource.name: AnimeSamaSource,
    FranimeSource.name: FranimeSource,
}

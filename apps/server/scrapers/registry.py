"""Sources connues : nom en base (table `sources`) -> classe. Ajouter une source = une ligne ici."""
from apps.server.scrapers.anikoto import AnikotoSource
from apps.server.scrapers.anime_sama import AnimeSamaSource
from apps.server.scrapers.franime import FranimeSource
from apps.server.scrapers.nakanime import NakanimeSource

SOURCES = {
    AnimeSamaSource.name: AnimeSamaSource,
    FranimeSource.name: FranimeSource,
    NakanimeSource.name: NakanimeSource,
    AnikotoSource.name: AnikotoSource,
}

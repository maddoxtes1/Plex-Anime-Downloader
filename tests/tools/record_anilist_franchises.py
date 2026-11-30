"""Enregistre de vraies fiches AniList pour les tests des franchises (tests/fixtures/anilist/franchises.json).

    python -m tests.tools.record_anilist_franchises

Parcourt toutes les relations ANIME (pas seulement celles qui fusionnent : les tests doivent voir
les crossovers « CHARACTER » pour vérifier qu'ils ne fusionnent pas) à partir de quelques fiches,
jusqu'à MAX_NODES. Ne garde que les champs utiles aux franchises.
"""
import json
from pathlib import Path

from apps.server.core.anilist import AniListClient
from apps.server.core.franchises import MERGE_RELATIONS

OUT = Path(__file__).parents[1] / "fixtures" / "anilist" / "franchises.json"
SEEDS = {
    15583: "Date A Live (Date A Bullet, films, OAV)",
    104454: "Isekai Quartet (crossover CHARACTER : Konosuba, Re:Zero, Overlord, Youjo Senki)",
    356: "Fate/stay night (versions ALTERNATIVE, spin-off)",
}
MAX_NODES = 400
KEEP = ("id", "title", "format", "episodes", "status", "startDate", "seasonYear", "isAdult", "genres", "relations")


def trim(media: dict) -> dict:
    out = {k: media.get(k) for k in KEEP}
    out["coverImage"] = {"large": (media.get("coverImage") or {}).get("large")}
    return out


def main():
    client = AniListClient()
    found: dict[int, dict] = {}
    todo = list(SEEDS)
    while todo and len(found) < MAX_NODES:
        batch, todo = todo[:50], todo[50:]
        for media in client.media_batch(batch):
            found[media["id"]] = trim(media)
            for edge in (media.get("relations") or {}).get("edges") or []:
                node = edge.get("node") or {}
                if node.get("type") != "ANIME" or node.get("id") in found or node.get("id") in todo:
                    continue
                # Les crossovers sont gardés comme voisins, mais on ne parcourt pas leur franchise.
                if edge.get("relationType") in MERGE_RELATIONS or media["id"] in SEEDS:
                    todo.append(node["id"])
        print(len(found), "fiches,", len(todo), "à faire")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"seeds": SEEDS, "media": sorted(found.values(), key=lambda m: m["id"])},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print("écrit :", OUT)


if __name__ == "__main__":
    main()

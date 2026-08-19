"""Persistance locale des favoris et de l'historique (§5).

L'historique de positions est la donnée la plus sensible du produit : ces tests vérifient
autant son bon fonctionnement que le fait qu'il reste effaçable pour de bon.
"""

from __future__ import annotations

import pytest

from locspoof.store import Store


def test_favorite_roundtrip(store: Store) -> None:
    created = store.add_favorite("Tour Eiffel", 48.8584, 2.2945)
    listed = store.list_favorites()

    assert [f.id for f in listed] == [created.id]
    assert listed[0].name == "Tour Eiffel"
    assert listed[0].lat == pytest.approx(48.8584)


def test_unnamed_favorite_falls_back_to_its_coordinates(store: Store) -> None:
    """Un favori sans nom reste identifiable — mieux qu'une ligne vide dans la liste."""
    favorite = store.add_favorite("   ", 48.8584, 2.2945)
    assert "48.8584" in favorite.name


def test_favorites_are_listed_most_recent_first(store: Store) -> None:
    store.add_favorite("A", 1.0, 1.0)
    store.add_favorite("B", 2.0, 2.0)
    assert [f.name for f in store.list_favorites()] == ["B", "A"]


def test_delete_favorite_reports_whether_it_existed(store: Store) -> None:
    favorite = store.add_favorite("A", 1.0, 1.0)
    assert store.delete_favorite(favorite.id) is True
    assert store.delete_favorite(favorite.id) is False


def test_session_is_recorded_at_its_start(store: Store) -> None:
    """Enregistrée à l'ouverture : une session coupée net doit laisser une trace, sinon
    l'historique perdrait justement les cas qui intéressent."""
    entry_id = store.start_session(48.8584, 2.2945, label="iPhone", transport="Wi-Fi")

    entry = store.list_history()[0]
    assert entry.id == entry_id
    assert entry.ended_at is None
    assert entry.duration_s is None
    assert entry.transport == "Wi-Fi"


def test_ended_session_carries_its_metrics(store: Store) -> None:
    entry_id = store.start_session(48.8584, 2.2945)
    store.end_session(entry_id, asserts=1698, outages=2)

    entry = store.list_history()[0]
    assert entry.asserts == 1698
    assert entry.outages == 2
    assert entry.duration_s is not None and entry.duration_s >= 0


def test_history_is_limited_and_ordered(store: Store) -> None:
    for i in range(5):
        store.start_session(float(i), 0.0)
    history = store.list_history(limit=3)

    assert len(history) == 3
    assert history[0].lat == pytest.approx(4.0)  # le plus récent d'abord


def test_clear_history_really_removes_everything(store: Store) -> None:
    """C'est le seul endroit où ces positions existent (§4) : l'effacement doit être réel."""
    for i in range(3):
        store.start_session(float(i), 0.0)

    assert store.clear_history() == 3
    assert store.list_history() == []


def test_store_survives_reopening(tmp_path) -> None:
    """Les favoris doivent traverser un redémarrage — c'est tout leur intérêt."""
    path = tmp_path / "persist.db"
    first = Store(path)
    first.add_favorite("Tour Eiffel", 48.8584, 2.2945)
    first.close()

    second = Store(path)
    try:
        assert [f.name for f in second.list_favorites()] == ["Tour Eiffel"]
    finally:
        second.close()

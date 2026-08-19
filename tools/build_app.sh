#!/usr/bin/env bash
# Construit LocSpoof Pro.app et l'installe dans /Applications.
#
#   ./tools/build_app.sh
#
# Trois étapes, dans cet ordre : l'icône, le serveur embarqué, puis l'application — le
# bundle Tauri embarque les deux premiers, donc les régénérer après serait sans effet.
set -euo pipefail

cd "$(dirname "$0")/.."

echo "==> Icônes"
uv run --with pillow python tools/make_icon.py | head -1

echo "==> Serveur embarqué (sidecar)"
uv run --with pyinstaller python tools/build_sidecar.py | tail -1

echo "==> Dépendances front"
(cd frontend && npm install --silent)

echo "==> Application"
(cd frontend/src-tauri && cargo tauri build --bundles app)

APP="frontend/src-tauri/target/release/bundle/macos/LocSpoof Pro.app"
if [ ! -d "$APP" ]; then
  echo "Bundle introuvable : $APP" >&2
  exit 1
fi

echo "==> Installation dans /Applications"
# L'ancienne version est retirée d'abord : `cp -R` par-dessus un bundle existant y
# laisserait des fichiers orphelins d'une version précédente.
rm -rf "/Applications/LocSpoof Pro.app"
cp -R "$APP" /Applications/

# Signature ad hoc : sans elle, macOS refuse de lancer un binaire modifié après coup.
# Ce n'est PAS la signature Developer ID ni la notarisation exigées pour distribuer
# (Phase 4) — c'est le minimum pour que l'application se lance sur cette machine.
codesign --force --deep --sign - "/Applications/LocSpoof Pro.app" 2>/dev/null || true

echo
echo "Installé : /Applications/LocSpoof Pro.app"
echo "L'application démarre son propre serveur : aucun terminal requis."

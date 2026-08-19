// Copie les dépendances front dans src/vendor/.
//
// En Node plutôt qu'en commandes shell : `mkdir -p` et `cp` n'existent pas sous Windows,
// et le script de vendorisation cassait donc la construction là-bas. `node:fs` est
// identique sur les trois systèmes.
import { mkdirSync, copyFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const target = join(root, "src", "vendor");
const source = join(root, "node_modules", "maplibre-gl", "dist");

mkdirSync(target, { recursive: true });
for (const file of ["maplibre-gl.js", "maplibre-gl.css"]) {
  copyFileSync(join(source, file), join(target, file));
  console.log(`vendor: ${file}`);
}

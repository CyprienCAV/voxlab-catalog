# VOXLAB Catalog (`voxlab-catalog`)

Catalogue officiel de packs vocaux à la demande (`.voxpack` & `catalog.json`) pour **[VOXLAB](https://github.com/CyprienCAV/voxlab)**, calibré pour **Garry’s Mod RP**.

*Official on-demand voice pack catalog (`.voxpack` & `catalog.json`) for **[VOXLAB](https://github.com/CyprienCAV/voxlab)**, tuned for **Garry’s Mod RP**.*

---

## Index en direct / Live Index

L’onglet **Catalogue** de VOXLAB lit directement ce fichier sur `main` :

```text
https://raw.githubusercontent.com/CyprienCAV/voxlab-catalog/main/catalog.json
```

Les archives binaires `.voxpack` ne sont **pas** stockées dans Git : elles sont générées de manière déterministe et publiées comme assets des **GitHub Releases** (`https://github.com/CyprienCAV/voxlab-catalog/releases/download/<tag>/<id>.voxpack`), puis vérifiées obligatoirement par empreinte **SHA-256** avant installation dans VOXLAB.

---

## 15 voix de lancement / 15 Launch Voices

Toutes les voix de lancement reposent sur le rack DSP natif Rust 48 kHz (zéro asset non libre, `performanceTier: "ultra-light"`, 1 à 3 macros de contrôle rapide, calibrées pour rester intelligibles sous la compression vocale Source / Garry’s Mod).

| ID | Nom (FR) | Name (EN) | Catégorie | Tier |
| :--- | :--- | :--- | :--- | :--- |
| `escargophone-marine` | Escargophone Marine | Marine Transponder Snail | `radio` | `ultra-light` |
| `radio-qg-tactique` | Radio QG Tactique | Tactical HQ Radio | `radio` | `ultra-light` |
| `geant-empereur` | Géant / Empereur | Giant / Emperor | `boss` | `ultra-light` |
| `entite-demoniaque` | Entité Démoniaque | Demonic Entity | `boss` | `ultra-light` |
| `cyborg-pacifista` | Cyborg / Pacifista | Cyborg / Pacifista | `scifi` | `ultra-light` |
| `spectre-ame` | Spectre / Âme Errante | Wraith / Wandering Soul | `ambiance` | `ultra-light` |
| `vieux-sage` | Vieux Sage | Old Sage | `human` | `ultra-light` |
| `mousse-enfant` | Mousse / Enfant | Cabin Boy / Child | `human` | `ultra-light` |
| `voix-feminine-dsp` | Voix Féminine DSP | Feminine DSP Voice | `human` | `ultra-light` |
| `megaphone-port` | Mégaphone de Port | Harbor Megaphone | `radio` | `ultra-light` |
| `casque-armure` | Casque / Armure | Helmet / Armor | `scifi` | `ultra-light` |
| `creature-abyssale` | Créature Abyssale | Abyssal Creature | `boss` | `ultra-light` |
| `caverne-cachot` | Caverne / Cachot | Cavern / Dungeon | `ambiance` | `ultra-light` |
| `narrateur-event` | Narrateur Événement | Event Narrator | `human` | `ultra-light` |
| `hologramme-glitche` | Hologramme Glitché | Glitched Hologram | `scifi` | `ultra-light` |

---

## Structure du dépôt / Repository Layout

```text
voxlab-catalog/
├── catalog.json                         # Index vérifié (schemaVersion: 1, SHA-256, sizeBytes, VoxCode)
├── sources/
│   ├── catalog-config.json              # Ordre canonique, tag par défaut et slug GitHub
│   └── packs/<id>.json                  # Sources JSON des 15 voix (alignées sur VOXPACK_SPEC.md)
├── scripts/
│   └── build_catalog.py                 # Générateur déterministe + validateur sécurité (Python 3 stdlib)
└── .github/workflows/
    └── publish-catalog.yml              # Validation PR + publication GitHub Release & sync catalog.json
```

---

## Génération & validation locales / Local Build & Validation

Aucune dépendance externe requise (Python 3.10+ bibliothèque standard uniquement) :

```bash
# Générer les 15 archives .voxpack déterministes (dist/packs/) + SHA256SUMS.txt + catalog.json
python3 scripts/build_catalog.py build --release-tag v1.0.0 --output dist --catalog-out catalog.json

# Auditer le schéma, les tailles exactes, les SHA-256, les VoxCode et la sécurité ZIP
python3 scripts/build_catalog.py verify --output dist --catalog catalog.json --expected-tag v1.0.0
```

### Garde-fous appliqués (`VOXPACK_SPEC.md`) / Security Guards

- Taille maximale par `.voxpack` : **10 Mo** compressés / **24 Mo** décompressés (anti zip-bomb).
- Maximum **12 nœuds DSP** et **3 macros** par voix, tous les flottants bornés et finis.
- **Zéro path traversal** : seules les entrées `manifest.json` et `assets/<fichier>` (`.wav`, `.ogg`, `.png`, `.jpg`, `.webp`) sont autorisées.
- **HTTPS uniquement** sur les domaines GitHub officiels (`github.com`, `raw.githubusercontent.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`).
- **Archives déterministes** (horodatage ZIP fixe, permissions Unix `0644`, Deflate niveau 9) : un build local et GitHub Actions produisent exactement le même SHA-256.

---

## Publication d’une release / Publishing a Release

Après fusion sur `main`, pousse un tag `v*` (ou lance **Actions → Publish VOXLAB Catalog → Run workflow**) :

```bash
git tag v1.0.0
git push origin v1.0.0
```

Le workflow [`.github/workflows/publish-catalog.yml`](.github/workflows/publish-catalog.yml) :
1. génère et audite les 15 archives `.voxpack` déterministes ;
2. vérifie le schéma JSON, `sizeBytes`, les empreintes SHA-256 et les `VoxCode` ;
3. publie les 15 `.voxpack` et `SHA256SUMS.txt` dans la GitHub Release (`softprops/action-gh-release@v2`) ;
4. synchronise (ou confirme l’exactitude de) `catalog.json` à la racine de `main`.

---

## Licence / License

Distribué sous licence **MIT** — voir [LICENSE](LICENSE).

#!/usr/bin/env bash
# homeOS — scripts/prepare-imports.sh
# ══════════════════════════════════════════════════════════════
# Bascule, étape 2 : range les données de la sauvegarde (backup-current.sh)
# dans imports/<id>/, prêtes pour « Reprendre des données existantes » de
# l'assistant du portail, et convertit les anciennes configurations en
# config.yml (à coller dans l'assistant, mode expert).
#
#     prepare-imports.sh [options] <sauvegarde> <dossier homeOS>
#
#   <sauvegarde>      dossier homeos-bascule-AAAAMMJJ-HHMMSS/ produit par
#                     backup-current.sh (homeos-deploy.tar.gz, db/, SHA256SUMS)
#   <dossier homeOS>  dossier de déploiement (/home/pi/homeos) ou sa copie
#                     locale : seul son sous-dossier imports/ est écrit
#
# Options :
#   --dry-run         lister ce qui serait fait, sans rien écrire
#   --force           remplacer un imports/<id>/ ou une config déjà préparés
#   --no-convert      données seulement (pas de dépôt homeOS sous la main,
#                     par exemple directement sur le RPi)
#   --homeos DIR      racine du dépôt homeOS (défaut : déduite de ce script)
#
# Les configurations converties contiennent les secrets de l'ancienne prod :
# elles vont dans imports/.configs/<id>.yml (0600, dossier 0700, masqué dans
# le portail), jamais dans imports/<id>/ (qui est copié tel quel dans data/).
# ══════════════════════════════════════════════════════════════
set -euo pipefail

DRY=0
FORCE=0
CONVERT=1
HOMEOS_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)

usage() { awk '/^#     prepare-imports/{p=1} /^# Les configurations/{exit} p{sub(/^# ?/, ""); print}' "$0"; }

ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --force) FORCE=1 ;;
    --no-convert) CONVERT=0 ;;
    --homeos) HOMEOS_ROOT=${2:?--homeos attend un dossier}; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "option inconnue : $1" >&2; usage >&2; exit 2 ;;
    *) ARGS+=("$1") ;;
  esac
  shift
done
[ ${#ARGS[@]} -eq 2 ] || { usage >&2; exit 2; }

say() { printf '%s\n' "$*"; }
warn() { printf 'ATTENTION : %s\n' "$*" >&2; WARNINGS=$((WARNINGS + 1)); }
die() { printf 'ERREUR : %s\n' "$*" >&2; exit 1; }
WARNINGS=0

BACKUP=$(cd "${ARGS[0]}" 2>/dev/null && pwd) || die "${ARGS[0]} : sauvegarde introuvable"
[ -d "${ARGS[1]}" ] || die "${ARGS[1]} : dossier homeOS introuvable (le créer d'abord)"
DEST=$(cd "${ARGS[1]}" && pwd)
TARBALL="$BACKUP/homeos-deploy.tar.gz"
[ -f "$TARBALL" ] || die "$TARBALL introuvable : est-ce bien une sauvegarde de backup-current.sh ?"
IMPORTS="$DEST/imports"
CONFIGS="$IMPORTS/.configs"

# ── Correspondance ancienne prod → services homeOS ────────────────────────────
# <id>|<chemin dans l'ancien homeos-deploy/>|<filtre> (all : tout ; onnx : *.onnx)
MAP=(
  "data_broker|dashboard/dashboard_data|all"
  "main_dashboard|dashboard/home_model|onnx"
  "escarcelle|services/escarcelle_data|all"
  "jobsmith|services/jobsmith/data|all"
  "vigie|services/vigie/data|all"
  "zigbee2mqtt|infra/z2m-data|all"
)

if [ -f "$BACKUP/SHA256SUMS" ]; then
  say "Vérification des sommes SHA-256…"
  (cd "$BACKUP" && sha256sum -c --quiet SHA256SUMS) || die "sauvegarde altérée (SHA256SUMS)"
else
  warn "pas de SHA256SUMS : intégrité de la sauvegarde non vérifiée"
fi

TOP=$({ tar -tzf "$TARBALL" || true; } | head -1 | cut -d/ -f1)
[ -n "$TOP" ] || die "$TARBALL vide"

# ── --dry-run : inventaire sans extraction ────────────────────────────────────
if [ "$DRY" -eq 1 ]; then
  LISTING=$(tar -tzf "$TARBALL")
  say "Données (vers $IMPORTS/<id>/) :"
  for entry in "${MAP[@]}"; do
    IFS='|' read -r id rel filter <<< "$entry"
    n=$(grep -c "^$TOP/$rel/." <<< "$LISTING" || true)
    if [ "$n" -gt 0 ]; then
      state="à préparer"
      [ -e "$IMPORTS/$id" ] && state=$([ "$FORCE" -eq 1 ] && echo "remplacé (--force)" || echo "déjà préparé : ignoré")
      say "  - $id ← $rel ($n entrées, $filter) : $state"
    else
      say "  - $id ← $rel : absent de la sauvegarde"
    fi
  done
  if [ "$CONVERT" -eq 1 ]; then
    say "Configurations (vers $CONFIGS/<id>.yml) : data_broker, main_dashboard, extended_dashboard,"
    say "  file_transfer, vigie, escarcelle, datasette, zigbee2mqtt, jobsmith (selon les fichiers présents)"
  fi
  say "--dry-run : rien n'a été écrit."
  exit 0
fi

# ── Extraction (dans imports/ : même système de fichiers, déplacements sans
#    copie ; dossier en « . », masqué dans le portail) ─────────────────────────
umask 022
mkdir -p "$IMPORTS"
WORK=$(mktemp -d "$IMPORTS/.extraction-XXXXXX")
trap 'rm -rf "$WORK"' EXIT
say "Extraction de $(basename "$TARBALL")…"
tar -xzf "$TARBALL" -C "$WORK"
OLD="$WORK/$TOP"

# Une base sans copie vérifiée dont le journal WAL existait : la copie brute peut
# être incomplète. Les copies de db/ (API de sauvegarde de SQLite) la remplacent.
prepare_data() {
  local id=$1 rel=$2 filter=$3 src="$OLD/$2" dst="$IMPORTS/$1" f sub
  if [ ! -d "$src" ]; then
    say "  - $id : $rel absent de la sauvegarde, rien à reprendre"
    return
  fi
  if [ -e "$dst" ]; then
    if [ "$FORCE" -eq 0 ]; then
      say "  - $id : imports/$id existe déjà, ignoré (--force pour le remplacer)"
      return
    fi
    rm -rf "$dst"
  fi
  if [ "$filter" = onnx ]; then
    mkdir -p "$dst"
    find "$src" -maxdepth 1 -type f -name '*.onnx' -exec cp -p {} "$dst/" \;
  else
    mv "$src" "$dst"
  fi
  # Journaux SQLite : jamais repris (ils iraient avec la copie brute, pas avec
  # la copie vérifiée posée ci-dessous).
  while IFS= read -r -d '' f; do
    sub=${f#"$dst"/}
    case "$sub" in *-wal) base=${sub%-wal} ;; *-shm) base=${sub%-shm} ;; *) base=${sub%-journal} ;; esac
    if [ ! -f "$BACKUP/db/$rel/$base" ]; then
      warn "$id : $base avait un journal ($(basename "$f")) sans copie vérifiée dans db/ : vérifier la base"
    fi
    rm -f "$f"
  done < <(find "$dst" -type f \( -name '*-wal' -o -name '*-shm' -o -name '*-journal' \) -print0)
  if [ -d "$BACKUP/db/$rel" ] && [ "$filter" = all ]; then
    while IFS= read -r -d '' f; do
      sub=${f#"$BACKUP/db/$rel"/}
      mkdir -p "$dst/$(dirname "$sub")"
      cp -p "$f" "$dst/$sub"
    done < <(find "$BACKUP/db/$rel" -type f -print0)
  fi
  say "  - $id ← $rel : $(find "$dst" -type f | wc -l) fichiers, $(du -sh "$dst" | cut -f1)"
}

say "Données (vers $IMPORTS/<id>/) :"
for entry in "${MAP[@]}"; do
  IFS='|' read -r id rel filter <<< "$entry"
  prepare_data "$id" "$rel" "$filter"
done

# ── Configurations ────────────────────────────────────────────────────────────
find_project() {  # nom → dossier dans prod/, dev/ ou lab/ du dépôt homeOS
  local stage
  for stage in prod dev lab; do
    if [ -d "$HOMEOS_ROOT/$stage/$1" ]; then printf '%s\n' "$HOMEOS_ROOT/$stage/$1"; return 0; fi
  done
  return 1
}
python_for() {  # dossier de projet → python de son venv, sinon python3
  if [ -x "$1/.venv/bin/python" ]; then printf '%s\n' "$1/.venv/bin/python"; else printf 'python3\n'; fi
}

CONVERTED=()
FAILED=()
# convert <id> <ancien fichier (relatif à l'ancienne prod ou absolu)> <commande…>
convert() {
  local id=$1 old=$2 out="$CONFIGS/$1.yml" rc=0
  shift 2
  [ "${old:0:1}" = / ] || old="$OLD/$old"
  if [ ! -f "$old" ]; then
    say "  - $id : $(basename "$old") absent, config par défaut du catalogue"
    return
  fi
  if [ -e "$out" ]; then
    if [ "$FORCE" -eq 0 ]; then
      say "  - $id : .configs/$id.yml existe déjà, ignoré (--force pour le refaire)"
      return
    fi
    rm -f "$out"
  fi
  "$@" "$old" "$out" > "$WORK/convert.log" 2>&1 || rc=$?
  sed 's/^/      /' "$WORK/convert.log"
  if [ -f "$out" ]; then
    chmod 600 "$out"
    CONVERTED+=("$id")
    if [ "$rc" -ne 0 ]; then
      warn "$id : config écrite mais à corriger (code $rc, voir ci-dessus)"
    fi
  else
    warn "$id : conversion impossible (code $rc)"
    FAILED+=("$id")
  fi
}
converter() {  # <projet> <script relatif> → commande « python script »
  local dir
  dir=$(find_project "$1") || { printf 'false\n'; return; }
  printf '%s\n%s\n' "$(python_for "$dir")" "$dir/$2"
}

if [ "$CONVERT" -eq 1 ]; then
  [ -d "$HOMEOS_ROOT/prod" ] || die "$HOMEOS_ROOT n'est pas le dépôt homeOS (--homeos, ou --no-convert)"
  OLDCFG="$(find_project deployer)/scripts/old_config.py"
  DEPLOYER_PY=$(python_for "$(find_project deployer)")
  mkdir -p "$CONFIGS"
  chmod 700 "$CONFIGS"
  say "Configurations (vers $CONFIGS/<id>.yml) :"
  for svc in data_broker main_dashboard extended_dashboard; do
    mapfile -t cmd < <(converter "$svc" tools/convert_config.py)
    convert "$svc" dashboard/config_dashboard.py "${cmd[@]}"
  done
  mapfile -t cmd < <(converter file_transfer tools/convert_config.py)
  convert file_transfer dashboard/config_filetransfer.py "${cmd[@]}"
  VIGIE=$(find_project vigie || true)
  convert vigie services/vigie.env python3 "$VIGIE/server/tools/convert_env.py"
  ESC=$(find_project escarcelle || true)
  convert escarcelle services/docker-compose.yml \
    "$DEPLOYER_PY" "$OLDCFG" escarcelle "$ESC/server/config.example.yml"
  DSET=$(find_project datasette || true)
  convert datasette dashboard/docker-compose.yml \
    "$DEPLOYER_PY" "$OLDCFG" datasette "$DSET/config.example.yml"
  convert zigbee2mqtt infra/docker-compose.yml "$DEPLOYER_PY" "$OLDCFG" zigbee2mqtt
  convert jobsmith "$BACKUP/jobsmith-config.json" "$DEPLOYER_PY" "$OLDCFG" jobsmith
fi

# ── Bilan ─────────────────────────────────────────────────────────────────────
say ""
say "Prêt dans $IMPORTS :"
for d in "$IMPORTS"/*/; do [ -d "$d" ] && say "  imports/$(basename "$d")/"; done
if [ ${#CONVERTED[@]} -gt 0 ]; then
  say "Configurations (secrets : ne pas les copier ailleurs, les supprimer après l'installation) :"
  for id in "${CONVERTED[@]}"; do say "  imports/.configs/$id.yml"; done
fi
if [ "$DEST" != /home/pi/homeos ]; then
  say "Copie vers le RPi (en tant que pi = uid 1000, celui du portail) :"
  say "  rsync -a $IMPORTS/ pi@<rpi>:/home/pi/homeos/imports/"
fi
if [ ${#FAILED[@]} -gt 0 ]; then
  say "Conversions en échec : ${FAILED[*]} (config à saisir dans l'assistant)"
fi
[ "$WARNINGS" -eq 0 ] || say "$WARNINGS avertissement(s) ci-dessus."

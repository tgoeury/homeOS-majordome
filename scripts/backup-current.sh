#!/usr/bin/env bash
# homeOS — scripts/backup-current.sh
# ══════════════════════════════════════════════════════════════
# Bascule, étape 1 : sauvegarde complète de la prod actuelle (stacks lancées à
# la main depuis /home/pi/homeos-deploy/*/docker-compose.yml) avant l'amorçage
# du deployer. À lancer par Thomas, sur le RPi, en root :
#
#     sudo ./backup-current.sh --dry-run     # liste ce qui serait fait
#     sudo ./backup-current.sh               # arrête les stacks et sauvegarde
#
# Options :
#   --dry-run        ne rien arrêter ni écrire : lister seulement
#   --restart        relancer les stacks après la sauvegarde (répétition à blanc)
#   --source DIR     ancienne prod (défaut : /home/pi/homeos-deploy)
#   --dest DIR       où créer la sauvegarde (défaut : /home/pi)
#
# Produit DEST/homeos-bascule-AAAAMMJJ-HHMMSS/ :
#   LISEZMOI.txt            contenu et rappel
#   containers.txt          conteneurs avant l'arrêt (docker ps -a)
#   homeos-deploy.tar.gz    tout l'ancien dossier (configs et secrets compris)
#   db/<chemin>             copie cohérente de chaque base SQLite (API de
#                           sauvegarde de SQLite) ; integrity_check passé
#   volumes/<volume>.tar.gz volumes Docker de Mosquitto (données retenues)
#   jobsmith-config.json    config.json de l'ancienne image jobsmith (si trouvé)
#   SHA256SUMS              somme de chaque fichier produit
#
# La sauvegarde contient tous les secrets de la prod : dossier en 0700, à
# copier sur le NAS, jamais dans un dépôt.
# ══════════════════════════════════════════════════════════════
set -euo pipefail

SRC=/home/pi/homeos-deploy
DEST=/home/pi
DRY=0
RESTART=0

usage() { awk '/^# Bascule/{p=1} /^# Produit/{exit} p{sub(/^# ?/, ""); print}' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --restart) RESTART=1 ;;
    --source) SRC=${2:?--source attend un dossier}; shift ;;
    --dest) DEST=${2:?--dest attend un dossier}; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "argument inconnu : $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

say() { printf '%s\n' "$*"; }
warn() { printf 'ATTENTION : %s\n' "$*" >&2; }
die() { printf 'ERREUR : %s\n' "$*" >&2; exit 1; }

[ -d "$SRC" ] || die "$SRC introuvable (--source)"
SRC=$(cd "$SRC" && pwd)
[ -d "$DEST" ] || die "$DEST introuvable (--dest)"
DEST=$(cd "$DEST" && pwd)
case "$DEST/" in "$SRC"/*) die "--dest ne peut pas être dans $SRC (la sauvegarde se sauvegarderait)" ;; esac
command -v docker >/dev/null || die "docker introuvable"
command -v python3 >/dev/null || die "python3 introuvable (copie des bases SQLite)"
if [ "$(id -u)" -ne 0 ] && [ "$DRY" -eq 0 ]; then
  warn "lancé sans root : certains fichiers des conteneurs peuvent être illisibles (relancer avec sudo)"
fi

STAMP=$(date +%Y%m%d-%H%M%S)
OUT="$DEST/homeos-bascule-$STAMP"

# ── Inventaire ────────────────────────────────────────────────────────────────
STACKS=()
for f in "$SRC"/*/docker-compose.yml; do
  [ -f "$f" ] && STACKS+=("$(dirname "$f")")
done
[ ${#STACKS[@]} -gt 0 ] || die "aucune stack dans $SRC/*/docker-compose.yml"

# Bases SQLite : reconnues à leur en-tête (« SQLite format 3 »), pas à leur nom
# (le database.db de zigbee2mqtt est du JSON).
DBS=()
while IFS= read -r -d '' f; do
  if [ "$(head -c 15 "$f" 2>/dev/null || true)" = "SQLite format 3" ]; then
    DBS+=("${f#"$SRC"/}")
  fi
done < <(find "$SRC" -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0 | sort -z)

VOLUMES=()
while IFS= read -r v; do
  [ -n "$v" ] && VOLUMES+=("$v")
done < <(docker volume ls -q | grep -E '(^|_)mosquitto-data$' || true)

say "Ancienne prod : $SRC"
say "Stacks (arrêtées pendant la sauvegarde) :"
for s in "${STACKS[@]}"; do say "  - ${s#"$SRC"/}"; done
say "Bases SQLite copiées et vérifiées :"
if [ ${#DBS[@]} -eq 0 ]; then say "  (aucune)"; fi
for d in "${DBS[@]}"; do say "  - $d"; done
say "Volumes Docker exportés :"
if [ ${#VOLUMES[@]} -eq 0 ]; then say "  (aucun volume mosquitto-data trouvé)"; fi
for v in "${VOLUMES[@]}"; do say "  - $v"; done
say "Archive : $OUT"

if [ "$DRY" -eq 1 ]; then
  say "--dry-run : rien n'a été arrêté ni écrit."
  exit 0
fi

# ── Sauvegarde ────────────────────────────────────────────────────────────────
umask 077
mkdir -p "$OUT/db" "$OUT/volumes"
chmod 700 "$OUT"

docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' > "$OUT/containers.txt" || true

# config.json de jobsmith : dans l'image, pas dans un dossier monté.
if docker cp jobsmith:/app/config.json "$OUT/jobsmith-config.json" 2>/dev/null; then
  say "jobsmith : config.json copié depuis le conteneur"
else
  warn "conteneur jobsmith introuvable : config.json non copié (la config par défaut s'appliquera)"
fi

say "Arrêt des stacks…"
for s in "${STACKS[@]}"; do
  (cd "$s" && docker compose stop) || die "arrêt impossible : $s"
done

FAILED=()
copy_db() {
  python3 - "$1" "$2" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src)
d = sqlite3.connect(dst)
try:
    s.backup(d)
    result = d.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    s.close()
    d.close()
print(result)
sys.exit(0 if result == "ok" else 1)
PY
}
for d in "${DBS[@]}"; do
  mkdir -p "$OUT/db/$(dirname "$d")"
  if res=$(copy_db "$SRC/$d" "$OUT/db/$d" 2>&1); then
    say "  ok   $d"
  else
    say "  ÉCHEC $d : $res"
    FAILED+=("$d")
  fi
done

say "Archive de $SRC…"
tar --numeric-owner -C "$(dirname "$SRC")" -czf "$OUT/homeos-deploy.tar.gz" "$(basename "$SRC")"

for v in "${VOLUMES[@]}"; do
  say "Export du volume $v…"
  docker run --rm -v "$v":/v:ro -v "$OUT/volumes":/out eclipse-mosquitto:2 \
    tar -czf "/out/$v.tar.gz" -C /v . || { warn "export du volume $v impossible"; FAILED+=("volume $v"); }
done

cat > "$OUT/LISEZMOI.txt" <<EOF
Sauvegarde homeOS avant bascule — $STAMP
Source : $SRC (stacks arrêtées pendant la copie)

homeos-deploy.tar.gz   tout l'ancien dossier, secrets compris (tar --numeric-owner)
db/                    copies cohérentes des bases SQLite (integrity_check = ok)
volumes/               volumes Docker de Mosquitto
jobsmith-config.json   config.json de l'ancienne image jobsmith (si présent)
containers.txt         conteneurs avant l'arrêt
SHA256SUMS             vérifier : sha256sum -c SHA256SUMS

Suite : prod/deployer/docs/bascule.md (prepare-imports.sh, puis amorçage).
Retour arrière : relancer « docker compose up -d » dans chaque dossier de $SRC.
EOF

(cd "$OUT" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)

if [ -n "${SUDO_UID:-}" ]; then
  chown -R "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$OUT"
fi

if [ "$RESTART" -eq 1 ]; then
  say "Relance des stacks (--restart)…"
  for s in "${STACKS[@]}"; do
    (cd "$s" && docker compose start) || warn "relance impossible : $s"
  done
else
  say "Les stacks restent arrêtées (relance : cd <stack> && docker compose start)."
fi

say ""
say "Sauvegarde : $OUT ($(du -sh "$OUT" | cut -f1))"
say "À copier sur le NAS AVANT la suite, par exemple :"
say "  rsync -a $OUT/ <nas>:/volume1/backups/$(basename "$OUT")/"
if [ ${#FAILED[@]} -gt 0 ]; then
  say "Échecs : ${FAILED[*]}"
  exit 1
fi
